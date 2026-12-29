"""Default-locked subagent delegation guard for FrostByte PreToolUse hooks.

Design invariants:
- Default LOCKED for ``invoke_subagent`` and ``define_subagent``.
- ``manage_subagents`` is NEVER locked so active/runaway subagents can always be listed or killed.
- Unlock grants are read ONLY from the latest ``USER_EXPLICIT`` entry in Antigravity's
  ``transcript.jsonl`` (never from model output, env vars, or mutable config files).
- Grants are scoped to ``(session_id, user_step)`` and expire automatically when:
  1. The owner sends a new prompt without an explicit unlock marker, OR
  2. The grant TTL (based on the ``USER_EXPLICIT`` entry's ``created_at``) expires, OR
  3. The per-turn call quota is exhausted.
- Tamper guard denies model write/edit/shell mutations targeting ``transcript.jsonl``,
  ``subagent_lock_*`` state/telemetry files, or installed ``hooks.json``.
- Telemetry records only measurable counts/events (never fabricated "tokens saved" numbers).
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time
from pathlib import Path
from typing import Any

LOCKED_SUBAGENT_TOOLS = frozenset({"invoke_subagent", "define_subagent"})
EXEMPT_SUBAGENT_TOOLS = frozenset({"manage_subagents"})

DEFAULT_GRANT_MAX_CALLS = 4
MAX_GRANT_CALLS = 8
DEFAULT_GRANT_TTL_S = 900  # 15 minutes
MAX_GRANT_TTL_S = 1800  # 30 minutes
ORCHESTRATOR_GRANT_MAX_CALLS = 8
ORCHESTRATOR_GRANT_TTL_S = 1800

SUBAGENT_LOCK_LABEL = "subagent ditolak gembok"
EVENTS_FILENAME = "subagent_lock_events.jsonl"
STATE_FILENAME = "subagent_lock_state.json"

# Explicit owner-only markers that must appear at the start of a line (not inside backticks or quotes).
# Examples:
#   [ALLOW_SUBAGENT]
#   [ALLOW_SUBAGENT:2]
#   [ALLOW_SUBAGENT:10m]
#   [ALLOW_SUBAGENT:2:10m]
#   /allow-subagent
#   /allow-subagent:2
#   [ORCHESTRATOR]
_OWNER_MARKER_LINE_RE = re.compile(
    r"^[ \t]*(?:"
    r"\[(?P<bracket_kind>ALLOW_SUBAGENT|ORCHESTRATOR)(?::(?P<bracket_opts>[0-9mM:]{1,12}))?\]"
    r"|/(?P<slash_kind>allow-subagent|orchestrator)(?::(?P<slash_opts>[0-9mM:]{1,12}))?"
    r")(?=$|[ \t\r\n.,;:\-])",
    re.MULTILINE,
)

_WRITE_TOOL_NAMES = frozenset(
    {
        "write_file",
        "write_to_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "fb_apply_edits",
    }
)
_SHELL_TOOL_NAMES = frozenset({"run_command", "fb_execute", "ctx_execute", "fb_batch", "ctx_batch"})

# Targets that the model must never mutate via tools to forge an unlock or disable the lock.
_PROTECTED_PATH_MARKERS = (
    "transcript.jsonl",
    "transcript_full.jsonl",
    ".system_generated/logs",
    EVENTS_FILENAME,
    STATE_FILENAME,
)

_SHELL_MUTATION_RE = re.compile(
    r"(?:>>?|\bSet-Content\b|\bAdd-Content\b|\bOut-File\b|\bRemove-Item\b|\bClear-Content\b"
    r"|\bMove-Item\b|\bCopy-Item\b|\bRename-Item\b|\btee\b|\bsed\s+-i\b|\brm\b|\bdel\b|\bmv\b|\bcp\b"
    r"|\bwrite_text\b|\bwrite_bytes\b|\bunlink\b|\breplace\s*\(|\btruncate\b"
    r"|\bopen\s*\([^)]*['\"][wax+][^'\"]*['\"])",
    re.IGNORECASE,
)

# Python-only mutation primitives (avoids false positives on comparison `>`, `->`, or `str.replace()`).
_PYTHON_MUTATION_RE = re.compile(
    r"(?:\bwrite_text\b|\bwrite_bytes\b|\bunlink\b|\btruncate\b"
    r"|\bopen\s*\([^)]*['\"][wax+][^'\"]*['\"]"
    r"|\bos\.(?:remove|unlink|rename|replace|truncate|chmod|system|popen)\b"
    r"|\bshutil\.(?:rmtree|move|copy|copy2|copyfile)\b"
    r"|\bsubprocess\."
    r"|\.(?:rename)\s*\("
    r"|\b(?:exec|eval)\s*\()",
    re.IGNORECASE,
)


def _normalize_path_str(raw: str) -> str:
    return raw.replace("\\", "/").strip().lower()


def _is_protected_lock_path(raw_path: str) -> bool:
    norm = _normalize_path_str(raw_path)
    if not norm:
        return False
    for marker in _PROTECTED_PATH_MARKERS:
        if marker in norm:
            return True
    # Protect installed Antigravity hooks.json (user-level runtime hooks), while allowing
    # repo-local development edits to plugin/hooks.json in a workspace.
    if norm.endswith("/.gemini/config/hooks.json") or norm.endswith("/.gemini/config/plugins/frostbyte/hooks.json"):
        return True
    return False


def _extract_write_target_paths(tool_name: str, args: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    if tool_name == "fb_apply_edits":
        for ed in args.get("edits") or []:
            if isinstance(ed, dict) and ed.get("path"):
                paths.append(str(ed["path"]))
        return paths
    for key in ("Path", "path", "TargetFile", "target_file", "AbsolutePath", "file_path", "FilePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    return paths


def _extract_shell_snippets(tool_name: str, args: dict[str, Any]) -> list[str]:
    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        return [cmd] if cmd.strip() else []
    if tool_name in {"fb_execute", "ctx_execute"}:
        code = str(args.get("code") or "")
        return [code] if code.strip() else []
    if tool_name in {"fb_batch", "ctx_batch"}:
        out: list[str] = []
        for item in args.get("commands") or []:
            if isinstance(item, dict):
                c = str(item.get("command") or item.get("code") or item.get("cmd") or "")
            else:
                c = str(item or "")
            if c.strip():
                out.append(c)
        return out
    return []


def check_subagent_lock_tamper(
    tool_name: str,
    args: dict[str, Any],
    *,
    sid: str = "",
    data_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Block model attempts to mutate transcript.jsonl, lock state/telemetry, or runtime hooks.json."""
    if tool_name in _WRITE_TOOL_NAMES:
        for p in _extract_write_target_paths(tool_name, args):
            if _is_protected_lock_path(p):
                if data_dir is not None:
                    record_subagent_lock_event(
                        data_dir,
                        sid=sid,
                        user_step="",
                        tool=tool_name,
                        status="tamper_denied",
                        reason="protected_lock_path",
                        target_model="",
                        target_type="",
                        attempt=0,
                    )
                return {
                    "decision": "deny",
                    "reason": (
                        "Subagent lock tamper guard: modifying transcript logs, subagent lock state, "
                        "or installed runtime hooks.json is forbidden."
                    ),
                }
        return None

    if tool_name in _SHELL_TOOL_NAMES:
        is_python_exec = tool_name in {"fb_execute", "ctx_execute"} and (
            str(args.get("language") or "python").strip().lower() in {"", "py", "python", "python3"}
        )
        mut_re = _PYTHON_MUTATION_RE if is_python_exec else _SHELL_MUTATION_RE
        for snippet in _extract_shell_snippets(tool_name, args):
            norm = _normalize_path_str(snippet)
            mentions_protected = any(m in norm for m in _PROTECTED_PATH_MARKERS) or (
                ".gemini/config/hooks.json" in norm
                or ".gemini/config/plugins/frostbyte/hooks.json" in norm
            )
            if mentions_protected and mut_re.search(snippet):
                if data_dir is not None:
                    record_subagent_lock_event(
                        data_dir,
                        sid=sid,
                        user_step="",
                        tool=tool_name,
                        status="tamper_denied",
                        reason="protected_lock_shell_mutation",
                        target_model="",
                        target_type="",
                        attempt=0,
                    )
                return {
                    "decision": "deny",
                    "reason": (
                        "Subagent lock tamper guard: shell mutation of transcript logs, subagent lock state, "
                        "or installed runtime hooks.json is forbidden."
                    ),
                }
    return None


def parse_owner_unlock_grant(prompt_text: str) -> dict[str, Any] | None:
    """Parse an explicit owner unlock marker from a USER_EXPLICIT prompt.

    Returns ``{"kind": ..., "max_calls": int, "ttl_s": int}`` or ``None`` if no valid marker.
    Markers inside backticks or quotes (not at line start) are intentionally ignored so
    discussing ``[ALLOW_SUBAGENT]`` in prose never accidentally unlocks the guard.
    """
    if not prompt_text or not prompt_text.strip():
        return None
    m = _OWNER_MARKER_LINE_RE.search(prompt_text)
    if not m:
        return None
    kind_raw = (m.group("bracket_kind") or m.group("slash_kind") or "").strip().lower()
    opts_raw = (m.group("bracket_opts") or m.group("slash_opts") or "").strip()

    if "orchestrator" in kind_raw:
        max_calls = ORCHESTRATOR_GRANT_MAX_CALLS
        ttl_s = ORCHESTRATOR_GRANT_TTL_S
        kind = "orchestrator"
    else:
        max_calls = DEFAULT_GRANT_MAX_CALLS
        ttl_s = DEFAULT_GRANT_TTL_S
        kind = "allow_subagent"

    if opts_raw:
        for tok in opts_raw.split(":"):
            tok = tok.strip().lower()
            if not tok:
                continue
            if tok.endswith("m") and tok[:-1].isdigit():
                mins = int(tok[:-1])
                ttl_s = max(60, min(MAX_GRANT_TTL_S, mins * 60))
            elif tok.isdigit():
                cnt = int(tok)
                max_calls = max(1, min(MAX_GRANT_CALLS, cnt))

    return {"kind": kind, "max_calls": max_calls, "ttl_s": ttl_s}


def _parse_iso_ts(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            return datetime.datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def resolve_transcript_path(payload: dict[str, Any], sid: str) -> Path | None:
    """Resolve Antigravity transcript.jsonl path from hook payload or conversationId."""
    for key in ("transcriptPath", "transcript_path"):
        val = str(payload.get(key) or "").strip()
        if val:
            p = Path(val).expanduser()
            if p.is_file():
                return p
    if sid and sid != "default":
        cand = Path.home() / ".gemini" / "antigravity" / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        if cand.is_file():
            return cand
    return None


def read_latest_owner_turn(transcript_path: Path | None) -> dict[str, Any]:
    """Read ONLY the latest ``USER_EXPLICIT`` turn from Antigravity's ``transcript.jsonl``.

    Returns ``{"step": str, "prompt": str, "created_at_ts": float | None}``.
    Model/System entries are strictly ignored so the model can never forge an unlock marker.
    """
    if transcript_path is None or not transcript_path.is_file():
        return {"step": "", "prompt": "", "created_at_ts": None}
    try:
        fsize = transcript_path.stat().st_size
        if fsize > 262144:
            with transcript_path.open("rb") as fh:
                fh.seek(-262144, os.SEEK_END)
                raw_text = fh.read().decode("utf-8", errors="replace")
            lines = raw_text.splitlines()[1:]
        else:
            lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"step": "", "prompt": "", "created_at_ts": None}

    for ln in reversed(lines[-300:]):
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        src = str(rec.get("source") or "").strip().upper()
        if src != "USER_EXPLICIT":
            continue
        rec_type = str(rec.get("type") or "").strip().upper()
        if rec_type and rec_type != "USER_INPUT":
            continue
        content = rec.get("content")
        if not isinstance(content, str):
            continue
        m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
        if m:
            extracted = m.group(1).strip()
        elif "<SYSTEM_MESSAGE>" not in content:
            extracted = content.strip()
        else:
            continue
        if not extracted:
            continue
        return {
            "step": str(rec.get("step_index") if rec.get("step_index") is not None else "").strip(),
            "prompt": extracted,
            "created_at_ts": _parse_iso_ts(rec.get("created_at")),
        }
    return {"step": "", "prompt": "", "created_at_ts": None}


def _state_path(data_dir: Path) -> Path:
    return data_dir / "cache" / STATE_FILENAME


def _events_path(data_dir: Path) -> Path:
    return data_dir / "mitm" / EVENTS_FILENAME


def _load_state(data_dir: Path) -> dict[str, Any]:
    p = _state_path(data_dir)
    if not p.is_file():
        return {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(data_dir: Path, state: dict[str, Any]) -> None:
    p = _state_path(data_dir)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        # Keep state compact: retain only the most recent 64 turn keys.
        if len(state) > 64:
            items = sorted(
                state.items(),
                key=lambda kv: float((kv[1] or {}).get("updated_at", 0.0)) if isinstance(kv[1], dict) else 0.0,
            )
            state = dict(items[-64:])
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def record_subagent_lock_event(
    data_dir: Path,
    *,
    sid: str,
    user_step: str,
    tool: str,
    status: str,
    reason: str,
    target_model: str,
    target_type: str,
    attempt: int,
    now_ts: float | None = None,
) -> None:
    """Append one compact telemetry line to ``mitm/subagent_lock_events.jsonl``."""
    ts = float(now_ts if now_ts is not None else time.time())
    iso = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec: dict[str, Any] = {
        "ts": round(ts, 3),
        "iso": iso,
        "sid": sid[:48],
        "user_step": user_step[:24],
        "tool": tool[:40],
        "status": status,
        "reason": reason,
        "attempt": int(attempt),
    }
    if status in {"denied", "tamper_denied"}:
        rec["label"] = SUBAGENT_LOCK_LABEL
    if target_model:
        rec["target_model"] = target_model[:64]
    if target_type:
        rec["target_type"] = target_type[:48]
    ep = _events_path(data_dir)
    try:
        ep.parent.mkdir(parents=True, exist_ok=True)
        with ep.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        pass


def _build_deny_reason(tool_name: str, *, attempt: int, reason_code: str) -> str:
    if attempt <= 1:
        if reason_code == "grant_expired":
            prefix = f"Subagent lock active (owner grant expired): `{tool_name}` is blocked."
        elif reason_code == "grant_exhausted":
            prefix = f"Subagent lock active (owner grant quota reached): `{tool_name}` is blocked."
        else:
            prefix = f"Subagent lock active (default LOCKED): `{tool_name}` is blocked."
        return (
            f"{prefix} Complete this task yourself directly with local tools. "
            "Do NOT retry `invoke_subagent` or `define_subagent` with different names or arguments. "
            "Only the owner can unlock delegation per task by placing `[ALLOW_SUBAGENT]` on its own line."
        )
    return (
        f"Subagent lock active (repeat attempt #{attempt} in this turn): STOP calling `{tool_name}`. "
        "Do NOT retry with other names/arguments; do the work yourself immediately with local tools."
    )


def evaluate_subagent_lock(
    tool_name: str,
    args: dict[str, Any],
    *,
    payload: dict[str, Any],
    sid: str,
    data_dir: Path,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Evaluate PreToolUse lock for subagent tools.

    Returns ``None`` if the tool is not managed by the subagent lock,
    ``{"decision": "allow"}`` when explicitly permitted or exempt,
    or ``{"decision": "deny", "reason": ...}`` when locked.
    """
    if tool_name in EXEMPT_SUBAGENT_TOOLS:
        return {"decision": "allow"}
    if tool_name not in LOCKED_SUBAGENT_TOOLS:
        return None

    now = float(now_ts if now_ts is not None else time.time())
    target_model = str(args.get("Model") or args.get("model") or "").strip()
    target_type = str(args.get("TypeName") or args.get("type_name") or args.get("Name") or args.get("name") or "").strip()

    tr_path = resolve_transcript_path(payload, sid)
    owner_turn = read_latest_owner_turn(tr_path)
    user_step = owner_turn["step"] or "unknown"
    turn_key = f"{sid or 'default'}:{user_step}"

    state = _load_state(data_dir)
    entry = state.get(turn_key)
    if not isinstance(entry, dict):
        entry = {"denied": 0, "allowed": 0, "updated_at": now}

    grant = parse_owner_unlock_grant(owner_turn["prompt"])
    deny_reason_code = "locked_default"

    if grant is not None:
        created_at_ts = owner_turn["created_at_ts"]
        ttl_s = int(grant["ttl_s"])
        max_calls = int(grant["max_calls"])
        used_calls = int(entry.get("allowed", 0) or 0)
        expired = created_at_ts is not None and (now - created_at_ts) > ttl_s
        if expired:
            deny_reason_code = "grant_expired"
        elif used_calls >= max_calls:
            deny_reason_code = "grant_exhausted"
        else:
            entry["allowed"] = used_calls + 1
            entry["updated_at"] = now
            state[turn_key] = entry
            _save_state(data_dir, state)
            record_subagent_lock_event(
                data_dir,
                sid=sid or "default",
                user_step=user_step,
                tool=tool_name,
                status="allowed",
                reason=f"owner_grant:{grant['kind']}",
                target_model=target_model,
                target_type=target_type,
                attempt=entry["allowed"],
                now_ts=now,
            )
            return {"decision": "allow"}

    denied_attempts = int(entry.get("denied", 0) or 0) + 1
    entry["denied"] = denied_attempts
    entry["updated_at"] = now
    state[turn_key] = entry
    _save_state(data_dir, state)

    record_subagent_lock_event(
        data_dir,
        sid=sid or "default",
        user_step=user_step,
        tool=tool_name,
        status="denied",
        reason=deny_reason_code,
        target_model=target_model,
        target_type=target_type,
        attempt=denied_attempts,
        now_ts=now,
    )
    return {
        "decision": "deny",
        "reason": _build_deny_reason(tool_name, attempt=denied_attempts, reason_code=deny_reason_code),
    }


def summarize_subagent_lock_events(mitm_dir: Path, *, recent_limit: int = 20) -> dict[str, Any]:
    """Aggregate compact subagent lock telemetry for dashboard/CLI reporting."""
    ep = mitm_dir / EVENTS_FILENAME
    denied_count = 0
    allowed_count = 0
    tamper_denied_count = 0
    by_tool: dict[str, int] = {}
    recent: list[dict[str, Any]] = []
    if ep.is_file():
        try:
            with ep.open("r", encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        rec = json.loads(ln)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    st = str(rec.get("status") or "")
                    tool = str(rec.get("tool") or "")
                    if st == "denied":
                        denied_count += 1
                        if tool:
                            by_tool[tool] = by_tool.get(tool, 0) + 1
                    elif st == "tamper_denied":
                        tamper_denied_count += 1
                    elif st == "allowed":
                        allowed_count += 1
                    recent.append(rec)
                    if len(recent) > recent_limit:
                        recent.pop(0)
        except OSError:
            pass
    return {
        "default_locked": True,
        "label": SUBAGENT_LOCK_LABEL,
        "denied_count": denied_count,
        "allowed_count": allowed_count,
        "tamper_denied_count": tamper_denied_count,
        "by_tool": by_tool,
        "recent": list(reversed(recent)),
    }
