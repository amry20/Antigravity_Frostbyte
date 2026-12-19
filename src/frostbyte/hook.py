"""PreToolUse stdin/stdout JSON hook protocol handler for Antigravity & Gemini CLI."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from .config import Config
from .runner import encode_command_b64

_SKIP_CMD_RE = re.compile(
    r"^\s*(?:"
    r"frostbyte(?:\.exe)?\b"
    r"|(?:python(?:\d+(?:\.\d+)?)?|py(?:\s+-\d+(?:\.\d+)?)?)(?:\.exe)?\s+-m\s+frostbyte\b"
    r"|(?:vim|nvim|vi|nano|emacs|less|more|top|htop|btop|ssh|watch)\b"
    r"|(?:python|python3|node|irb|ghci|pwsh|powershell|cmd|bash|sh|zsh)\s*$"
    r"|cd(?:\s|$)"
    r")",
    re.IGNORECASE,
)

_NON_TEXT_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".tiff",
        ".tif",
        ".pdf",
        ".mp3",
        ".wav",
        ".ogg",
        ".flac",
        ".aac",
        ".m4a",
        ".mp4",
        ".webm",
        ".mov",
        ".avi",
        ".mkv",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".whl",
        ".exe",
        ".dll",
        ".pyd",
        ".so",
        ".dylib",
        ".pyc",
        ".pyo",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".bin",
        ".dat",
        ".onnx",
        ".pt",
        ".safetensors",
    }
)

_DATA_LOG_SUFFIXES = frozenset({".json", ".jsonl", ".ndjson"})
_CODE_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".mjs",
        ".cjs",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".kts",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".scala",
        ".lua",
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".psm1",
        ".sql",
        ".html",
        ".css",
        ".scss",
        ".vue",
        ".svelte",
        ".toml",
        ".yaml",
        ".yml",
    }
)
from .tool_policy import (
    DISCOVERY_TOOLS as _DISCOVERY_TOOL_NAMES,
    FILE_READ_TOOLS as _READ_TOOL_NAMES,
    MCP_DISCOVERY_TOOLS as _MCP_DISCOVERY_DEDUP_ONLY,
    MCP_SHELL_EXEC_TOOLS as _MCP_SHELL_EXEC_NAMES,
    URL_TOOLS as _URL_TOOL_NAMES,
    WRITE_TOOLS as _WRITE_TOOL_NAMES,
    read_range_key as _read_range_key,
    unwrap_tool_call as _unwrap_tool_call,
)
_GITHUB_REPO_URL_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?:/.*)?$",
    re.IGNORECASE,
)
_SESSION_READ_MAX_ENTRIES = 256
_SESSION_READ_MAX_STEP_GAP = 20
_SESSION_GUARD_MAX_ENTRIES = 128

_INTERACTIVE_FLAG_RE = re.compile(
    r"(?i)(?:\btail\s+.*-f\b|\bGet-Content\s+.*-Wait\b|\bdocker\s+(?:run|exec)\s+.*-[a-z]*i[a-z]*\b|\bFROSTBYTE_BYPASS\s*=\s*1\b)"
)


def _resolve_gate_sid(payload: dict[str, Any], sid: str, tool_name: str) -> str:
    """Gate sid: prefer the payload session id; when native tool payloads omit it
    (u18 leak), fall back to the single active gate-closed board and log the
    payload shape for a future exact mapping."""
    if sid:
        return sid
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return ""
    try:
        from . import collab_blackboard as _cb

        cdir = _cb.resolve_collab_dir()
        cands: list[tuple[float, str, str]] = []
        for bf in sorted(cdir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:6]:
            bb = _cb.load_blackboard(bf.stem, base_dir=cdir)
            if not bb or str(bb.get("session_key") or "") != bf.stem:
                continue
            live = (
                str(bb.get("debate_status") or "").strip().lower() in _cb.DEBATE_ACTIVE_STATUSES
                or bool(bb.get("plan_debate_log"))
            )
            if live and not _cb.is_plan_approved(bb) and not bb.get("escalation_flag"):
                cands.append((float(bf.stat().st_mtime), bf.stem, str(bb.get("workspace_cwd") or "").strip()))
        # u22: several gate-closed boards can coexist (abandoned sessions).
        # Prefer the candidate whose workspace owns the write target, newest
        # first; only fall back to uniqueness when no path is known.
        eff = ""
        _tc0 = (payload or {}).get("toolCall") if isinstance((payload or {}).get("toolCall"), dict) else {}
        _args0 = _tc0.get("args") if isinstance(_tc0.get("args"), dict) else _tc0
        _tpath = ""
        if isinstance(_args0, dict):
            _tpath = str(
                _args0.get("Path") or _args0.get("AbsolutePath") or _args0.get("TargetFile") or _args0.get("path") or ""
            ).strip()
        if _tpath:
            try:
                _tnorm = _tpath.replace("\\", "/").lower()
                _ws_match = [
                    (mt, stem) for mt, stem, ws in cands
                    if ws and _tnorm.startswith(ws.replace("\\", "/").rstrip("/").lower() + "/")
                ]
                # Path known: ONLY a workspace-owning board may gate it - other
                # projects must never be judged against this repo's gate.
                eff = max(_ws_match)[1] if _ws_match else ""
            except (OSError, ValueError):
                eff = ""
        elif len(cands) == 1:
            eff = cands[0][1]
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            diag = cdir.parent / "hook_diag.jsonl"
            if not diag.exists() or time.time() - diag.stat().st_mtime > 60.0:
                _tc = (payload or {}).get("toolCall") if isinstance((payload or {}).get("toolCall"), dict) else {}
                with diag.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "tool": tool_name,
                        "keys": sorted(str(k) for k in (payload or {}).keys())[:20],
                        "tc_keys": sorted(str(k) for k in _tc.keys())[:20],
                    }, ensure_ascii=False) + "\n")
        return eff
    except Exception:
        return ""


def _valid_session_id(payload: dict[str, Any]) -> str:
    conv_id = str(payload.get("conversationId") or payload.get("session_id") or "").strip()
    if not conv_id:
        # u19 diag: native PreToolUse payloads carry ids INSIDE toolCall only
        tc = payload.get("toolCall")
        if isinstance(tc, dict):
            conv_id = str(
                tc.get("sessionId") or tc.get("session_id") or tc.get("conversationId")
                or tc.get("conversation_id") or tc.get("chatId") or tc.get("chat_id") or ""
            ).strip()
    return conv_id if re.fullmatch(r"[A-Za-z0-9_-]{4,64}", conv_id) else ""


_QUOTED_CMD_SEGMENT_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
_READONLY_GOAL_CONSTRAINT_RE = re.compile(
    r"\b(?:jangan|don'?t|do\s+not|no)\s+(?:edit|ubah|modify|write|tulis|kerjakan|melakukan\s+perubahan|lakukan\s+perubahan)\b"
    r"|\bread[- ]?only\b",
    re.IGNORECASE,
)
_NEW_ACTION_DIRECTIVE_RE = re.compile(
    r"\b(?:perbaiki\w*|fix\b|kerjakan|terapkan|lakukan|eksekusi|implement\w*|ubah|edit\b|patch\b|refactor\b|build\b|buat|tambah|hapus|delete\b|remove\b)\b",
    re.IGNORECASE,
)
_PURE_APPLY_RE = re.compile(
    r"^(?:oke|ok|ya|sip|gas)?[,\s]*(?:terapkan|lakukan|lanjut(?:kan)?|kerjakan|eksekusi)"
    r"(?:\s+(?:semua(?:nya)?|perbaika\w*|rencana\w*|plan(?:nya)?))?[.!?]*$",
    re.IGNORECASE,
)
_TEST_EVIDENCE_CMD_RE = re.compile(
    r"\b(?:pytest|unittest|cargo\s+test|npm\s+test|go\s+test|vitest|jest|py_compile|install-plugin)\b",
    re.IGNORECASE,
)
_PY_MUTATION_RE = re.compile(
    r"(?i)(?:write_text|write_bytes|open\s*\([^)]*['\"][wax+]|unlink\s*\(|rmtree\s*\("
    r"|os\.(?:remove|rename|replace|mkdir|makedirs)\s*\(|shutil\.(?:rmtree|move|copy)\w*\s*\("
    r"|Path\([^)]*\)\.(?:touch|write_text|write_bytes|unlink|mkdir|rename|replace)\s*\("
    r"|mkdir\s*\(|\.rename\s*\(|\.commit\s*\(|git\s+(?:add|commit|push))"
)
_READONLY_MCP_TOOL_NAMES = frozenset(
    {"fb_read_slices", "fb_batch_search", "fb_search", "fb_stats", "fb_web_status"}
)


def _looks_like_test_evidence_command(cmd: str) -> bool:
    """Return True only for real test/verification commands (ignores keywords inside quoted args/reasons)."""
    raw = str(cmd or "").strip()
    if not raw:
        return False
    unquoted = _QUOTED_CMD_SEGMENT_RE.sub(" ", raw)
    for segment in re.split(r"&&|\|\||;", unquoted):
        seg = segment.strip()
        if not seg:
            continue
        if re.search(r"\bplan-vote\b", seg, re.IGNORECASE):
            continue
        if _TEST_EVIDENCE_CMD_RE.search(seg):
            return True
    return False


_CODEX_SHELL_TOOL_NAMES = frozenset({"bash", "shell", "exec_command", "shell_command"})


def _is_codex_hook_payload(payload: dict[str, Any]) -> bool:
    if not isinstance(payload, dict):
        return False
    if "toolCall" in payload or "hookEventName" in payload:
        return False
    return "hook_event_name" in payload or ("tool_name" in payload and "tool_input" in payload)


def _normalize_path(raw_path: str) -> str:
    try:
        resolved = str(Path(raw_path).expanduser().resolve())
    except OSError:
        resolved = os.path.abspath(raw_path)
    return os.path.normcase(resolved)


def _session_read_cache_path(cfg: Config, sid: str) -> Path:
    return cfg.cache_dir / "read_sessions" / f"{sid}.json"


def _compact_epoch_path(cache_dir: Path) -> Path:
    return cache_dir / "read_sessions" / "_compact_epoch.json"


def record_compaction_epoch(cache_dir: Path | None = None, *, ts: float | None = None) -> None:
    """Mark a context compaction boundary so pre-compaction reads are no longer dedup-blocked."""
    target_cache = cache_dir if cache_dir is not None else Config.from_env().cache_dir
    epoch_path = _compact_epoch_path(target_cache)
    prev_epoch = 0.0
    if epoch_path.is_file():
        try:
            prev_data = json.loads(epoch_path.read_text(encoding="utf-8"))
            if isinstance(prev_data, dict):
                prev_epoch = float(prev_data.get("ts", 0.0) or 0.0)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            prev_epoch = 0.0
    stamp = float(max(time.time(), datetime.now(timezone.utc).timestamp()) + 1e-5 if ts is None else ts)
    if ts is None and stamp <= prev_epoch:
        stamp = prev_epoch + 1e-5
    try:
        epoch_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = epoch_path.with_name(f".{epoch_path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps({"ts": stamp}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, epoch_path)
    except OSError:
        pass


def _get_compaction_epoch_ts(cfg: Config) -> float:
    epoch_path = _compact_epoch_path(cfg.cache_dir)
    if not epoch_path.is_file():
        return 0.0
    try:
        data = json.loads(epoch_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return float(data.get("ts", 0.0) or 0.0)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass
    return 0.0


def _load_session_reads(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return {
                str(k): v
                for k, v in data["entries"].items()
                if isinstance(k, str) and isinstance(v, dict)
            }
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_session_reads(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    try:
        if len(entries) > _SESSION_READ_MAX_ENTRIES:
            ordered = sorted(entries.items(), key=lambda kv: float(kv[1].get("ts", 0.0)))
            entries = dict(ordered[-_SESSION_READ_MAX_ENTRIES:])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps({"entries": entries}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _invalidate_session_reads(cfg: Config, sid: str, raw_path: str) -> None:
    if not sid or not raw_path:
        return
    cache_path = _session_read_cache_path(cfg, sid)
    entries = _load_session_reads(cache_path)
    if not entries:
        return
    norm_path = _normalize_path(raw_path)
    prefix = f"{norm_path}|"
    kept = {
        k: v
        for k, v in entries.items()
        if v.get("path") != norm_path and not k.startswith(prefix)
    }
    if len(kept) != len(entries):
        _save_session_reads(cache_path, kept)


def _check_and_record_session_read(
    cfg: Config,
    *,
    sid: str,
    tool_name: str,
    abs_path: str,
    args: dict[str, Any],
    step_idx: int | None,
) -> dict[str, Any] | None:
    if not (cfg.guard_read_dedup and cfg.guard_read_dedup_ttl_seconds > 0 and sid and abs_path):
        return None
    file_path = Path(abs_path)
    if file_path.suffix.lower() in _NON_TEXT_SUFFIXES:
        return None
    try:
        st = file_path.stat()
    except OSError:
        return None

    norm_path = _normalize_path(abs_path)
    rng_key = _read_range_key(tool_name, args)
    key = f"{norm_path}|{rng_key}"
    full_key = f"{norm_path}|None:None:None"
    cache_path = _session_read_cache_path(cfg, sid)
    entries = _load_session_reads(cache_path)
    now = time.time()
    compact_ts = _get_compaction_epoch_ts(cfg)
    prev = entries.get(key) or (entries.get(full_key) if key != full_key else None)
    retry_allows = 0
    warned_once = False
    if isinstance(prev, dict):
        prev_ts = float(prev.get("ts", 0.0))
        age = now - prev_ts
        prev_step = prev.get("step_idx")
        step_ok = (
            step_idx is None
            or not isinstance(prev_step, int)
            or abs(step_idx - prev_step) <= _SESSION_READ_MAX_STEP_GAP
        )
        compacted_since_read = compact_ts > float(prev.get("compact_epoch", 0.0)) and prev_ts <= compact_ts
        if (
            not compacted_since_read
            and 0.0 <= age <= cfg.guard_read_dedup_ttl_seconds
            and step_ok
            and prev.get("mtime_ns") == st.st_mtime_ns
            and prev.get("size") == st.st_size
        ):
            if not prev.get("warned_once"):
                prev["warned_once"] = True
                _save_session_reads(cache_path, entries)
                return {
                    "decision": "deny",
                    "reason": (
                        "Unchanged since earlier read in this session; reuse prior output "
                        "(or retry this exact read if prior output was compacted/lost)."
                    ),
                }
            prev_retries = int(prev.get("retry_allows", 0) or 0)
            if prev_retries >= 1:
                return {
                    "decision": "deny",
                    "reason": (
                        "Blocked repeated unchanged read in this session (already retried after warning). "
                        f'Reuse prior context, run `frostbyte read "{abs_path}" --outline` / `--symbol <name>`, or edit the file first.'
                    ),
                }
            warned_once = True
            retry_allows = prev_retries + 1

    entries[key] = {
        "path": norm_path,
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "ts": now,
        "step_idx": step_idx,
        "compact_epoch": compact_ts,
        "warned_once": warned_once,
        "retry_allows": retry_allows,
    }
    _save_session_reads(cache_path, entries)
    return None


def _session_guard_cache_path(cfg: Config, sid: str) -> Path:
    return cfg.cache_dir / "guard_sessions" / f"{sid}.json"


def _load_session_guard(path: Path) -> dict[str, Any]:
    default_state: dict[str, Any] = {
        "last_edit_ts": 0.0,
        "ledger_offset": 0,
        "discovery_streak": 0,
        "discovery_calls": {},
        "last_tool_sig": "",
        "last_tool_sig_epoch": 0.0,
        "prev_tool_sig": "",
        "prev_tool_sig_epoch": 0.0,
        "last_tool_step": None,
        "prev_tool_step": None,
        "no_diff_tool_turns": 0,
        "last_diff_hash": "",
        "last_user_marker": "",
    }
    if not path.is_file():
        return default_state
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "last_edit_ts": float(data.get("last_edit_ts", 0.0) or 0.0),
                "ledger_offset": max(0, int(data.get("ledger_offset", 0) or 0)),
                "discovery_streak": max(0, int(data.get("discovery_streak", 0) or 0)),
                "discovery_calls": (
                    {str(k): v for k, v in data["discovery_calls"].items() if isinstance(k, str) and isinstance(v, dict)}
                    if isinstance(data.get("discovery_calls"), dict)
                    else {}
                ),
                "last_tool_sig": str(data.get("last_tool_sig") or ""),
                "last_tool_sig_epoch": float(data.get("last_tool_sig_epoch", 0.0) or 0.0),
                "prev_tool_sig": str(data.get("prev_tool_sig") or ""),
                "prev_tool_sig_epoch": float(data.get("prev_tool_sig_epoch", 0.0) or 0.0),
                "last_tool_step": data.get("last_tool_step") if isinstance(data.get("last_tool_step"), int) and not isinstance(data.get("last_tool_step"), bool) else None,
                "prev_tool_step": data.get("prev_tool_step") if isinstance(data.get("prev_tool_step"), int) and not isinstance(data.get("prev_tool_step"), bool) else None,
                "no_diff_tool_turns": max(0, int(data.get("no_diff_tool_turns", 0) or 0)),
                "last_diff_hash": str(data.get("last_diff_hash") or ""),
                "last_user_marker": str(data.get("last_user_marker") or ""),
            }
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass
    return default_state


def _save_session_guard(path: Path, state: dict[str, Any]) -> None:
    try:
        calls = state.get("discovery_calls")
        if isinstance(calls, dict) and len(calls) > _SESSION_GUARD_MAX_ENTRIES:
            ordered = sorted(calls.items(), key=lambda kv: float(kv[1].get("ts", 0.0)))
            state["discovery_calls"] = dict(ordered[-_SESSION_GUARD_MAX_ENTRIES:])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _ledger_byte_size(ledger_path: Path) -> int:
    try:
        return ledger_path.stat().st_size if ledger_path.is_file() else 0
    except OSError:
        return 0


def _parse_iso_ts(raw_ts: Any) -> float | None:
    if not isinstance(raw_ts, str) or not raw_ts:
        return None
    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _count_consecutive_cmd_failures(
    cfg: Config,
    *,
    sid: str,
    cmd: str,
    ledger_offset: int,
    compact_ts: float,
    ttl_seconds: int,
) -> int:
    ledger_path = cfg.ledger_path
    if not sid or not cmd.strip() or not ledger_path.is_file():
        return 0
    try:
        file_size = ledger_path.stat().st_size
    except OSError:
        return 0
    if file_size <= ledger_offset:
        return 0
    tail_floor = max(0, file_size - 65536)
    seek_pos = max(ledger_offset, tail_floor)
    target_cmd = " ".join(cmd.split())
    now = time.time()
    ttl_cutoff = (now - ttl_seconds) if ttl_seconds > 0 else 0.0
    compact_floor = float(compact_ts) if compact_ts > 0 else 0.0
    consecutive = 0
    try:
        with ledger_path.open("rb") as fh:
            fh.seek(seek_pos)
            if seek_pos > ledger_offset and seek_pos > 0:
                fh.readline()
            for raw_line in fh:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                if entry.get("session_id") != sid:
                    continue
                if " ".join(str(entry.get("cmd", "")).split()) != target_cmd:
                    continue
                entry_ts = _parse_iso_ts(entry.get("ts"))
                if entry_ts is not None:
                    if ttl_seconds > 0 and entry_ts < ttl_cutoff:
                        continue
                    if compact_floor > 0 and entry_ts <= compact_floor:
                        continue
                exit_code = int(entry.get("exit_code", 0) or 0)
                if exit_code == 0:
                    consecutive = 0
                else:
                    consecutive += 1
    except (OSError, TypeError, ValueError):
        return 0
    return consecutive


def _session_executed_cmds(sid: str, *, limit_lines: int = 400, cap: int = 12) -> list[str]:
    """Successful (exit 0) commands this session actually ran, newest first.

    This is the only trustworthy record of execution: the model can write any
    command string into evidence, but here the command was really invoked.
    """
    out: list[str] = []
    try:
        lpath = Config.from_env().ledger_path
        if not lpath.is_file():
            return out
        try:
            lines = lpath.read_text(encoding="utf-8", errors="replace").splitlines()[-max(50, int(limit_lines)):]
        except OSError:
            return out
        for ln in reversed(lines):
            try:
                ent = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if str(ent.get("session_id") or "") != sid:
                continue
            try:
                if int(ent.get("exit_code")) != 0:
                    continue
            except (TypeError, ValueError):
                continue
            cmd = " ".join(str(ent.get("cmd") or "").split())
            if cmd and cmd not in out:
                out.append(cmd[:300])
                if len(out) >= cap:
                    break
    except Exception:
        return out
    return out


def _sync_verification_execution(sid: str, cdir: Any, board: dict[str, Any]) -> None:
    """Promote the plan's verification command from *declared* to *executed*.

    Reads the local command ledger for a successful run of the plan's --verify
    command in this session and records it on the board. Quality floor: an
    executor-authored plan may not converge on text alone, and this is the only
    place that can see execution evidence without asking the model to self-report.
    Also publishes the session's executed commands so objection evidence
    (`kind=test`) can be checked against what really ran.
    """
    try:
        from . import collab_blackboard

        executed = _session_executed_cmds(sid)
        if executed and list(board.get("debate_executed_cmds") or []) != executed:
            collab_blackboard.update_blackboard(sid, {"debate_executed_cmds": executed}, base_dir=cdir)
            board["debate_executed_cmds"] = executed

        ver = board.get("debate_verification") if isinstance(board.get("debate_verification"), dict) else {}
        cmds = [str(c).strip() for c in (ver.get("commands") or []) if str(c).strip()]
        if not cmds or ver.get("executed_at"):
            return
        if collab_blackboard.plan_author(board) != "main":
            return
        now = time.time()
        if now - float(ver.get("probe_at") or 0.0) < 10.0:
            return
        match = ""
        for cmd in executed:
            cmd_norm = cmd.lower()
            if any(
                " ".join(c.split()).lower() in cmd_norm or cmd_norm in " ".join(c.split()).lower()
                for c in cmds
            ):
                match = cmd
                break
        patch = dict(ver)
        patch["probe_at"] = now
        if match:
            patch["executed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            patch["executed_exit_code"] = 0
            patch["executed_cmd"] = match
        collab_blackboard.update_blackboard(sid, {"debate_verification": patch}, base_dir=cdir)
    except Exception:
        pass


def _check_collab_write_lock(sid: str) -> dict[str, Any] | None:
    """Block file mutations while the pre-execution gate is closed.

Authority model: the executor authors the plan and challengers only hold the gate
inside a bounded dissent window. This lock therefore never waits on remote
liveness - a silent/degraded relay cannot freeze the writer.
"""
    if not sid or sid == "default":
        return None
    try:
        from . import collab_blackboard, web_relay_store

        cdir = collab_blackboard.resolve_collab_dir()
        bpath, _ = collab_blackboard._board_paths(sid, cdir)
        if not bpath.is_file():
            return None
        board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
        _sync_verification_execution(sid, cdir, board)
        board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
        plan_cons = collab_blackboard.compute_plan_consensus(board)
        plan_round = int(board.get("plan_negotiation_round") or 0)
        if plan_cons == "approved":
            # Approved pre-execution plan opens the write-lock. A still-running read-only
            # Web Relay audit/QA task must not re-block the executor from applying the fix.
            # Bind the approval to this exact plan the first time we see it, so later
            # challenger dissent is post-approval review instead of a re-freeze
            # (a time-based approval - challenger window expired - has no write path).
            _ph = str(board.get("plan_hash") or "").strip()
            if _ph and str(board.get("plan_approved_hash") or "").strip() != _ph:
                try:
                    collab_blackboard.update_blackboard(
                        sid,
                        {"approved_plan_hash": _ph, "plan_approved_hash": _ph},
                        base_dir=cdir,
                    )
                except Exception:
                    pass
            return None
        if bool(board.get("escalation_flag")):
            return None
        # A debate is LIVE once its status is active or any turn is recorded:
        # the pre-plan grace window and failed/expired-task releases must NOT
        # open the write-lock mid-debate (u13/u14/u15b leaks).
        debate_live = (
            str(board.get("debate_status") or "").strip().lower()
            in collab_blackboard.DEBATE_ACTIVE_STATUSES
            or bool(board.get("plan_debate_log"))
        )
        if (plan_round >= 1 or plan_cons != "none" or debate_live) and not collab_blackboard.is_plan_approved(board):
            hv = str(board.get("helper_plan_vote") or "pending").strip().lower()
            rv = str(board.get("reviewer_plan_vote") or "pending").strip().lower()
            ev = str(board.get("executor_plan_vote") or "pending").strip().lower()
            if plan_cons != "rejected" and hv == "pending" and rv == "pending":
                pt_chk = board.get("pending_web_task")
                if not isinstance(pt_chk, dict) or not pt_chk:
                    if (
                        not debate_live
                        and not str(board.get("plan_hash") or "").strip()
                        and not str(board.get("plan_objection_note") or "").strip()
                        and not (board.get("plan_open_objections") or [])
                    ):
                        return None
                if isinstance(pt_chk, dict) and pt_chk:
                    pt_created = float(pt_chk.get("created_at") or 0.0)
                    pt_expired = pt_created > 0.0 and (time.time() - pt_created) >= float(
                        collab_blackboard.DEFAULT_PENDING_TASK_TTL_SECONDS
                    )
                    pt_tid = str(pt_chk.get("task_id") or "").strip()
                    pt_failed = False
                    if pt_tid and pt_tid != "prespin_pending":
                        try:
                            t_chk = web_relay_store.load_task(pt_tid)
                            pt_failed = isinstance(t_chk, dict) and str(t_chk.get("status") or "") in (
                                "failed",
                                "error",
                                "cancelled",
                                "timed_out",
                            )
                        except Exception:
                            pt_failed = False
                    if pt_expired or pt_failed:
                        # Task died mid-debate: keep the lock closed (the gate-hold
                        # redispatch machinery re-dispatches); releasing here let
                        # Main write files while the reviewer never finished (u15b).
                        if not debate_live:
                            return None
            pending_roles = [
                r
                for r in ("helper", "reviewer", "executor")
                if str(board.get(f"{r}_plan_vote") or "pending").strip().lower() != "agree"
            ]
            if pending_roles:
                roles_txt = ", ".join(pending_roles)
            else:
                # All votes agree but not approved -> name the real convergence blocker
                # (e.g. an actor that agreed but never signed off the contract) so Main
                # casts --contract-confirmed instead of asking the user to open the gate.
                roles_txt = "plan_hash mismatch"
                try:
                    _cn = [str(c.get("name") or "").strip() for c in (board.get("debate_agreed_contract") or []) if isinstance(c, dict) and str(c.get("name") or "").strip()]
                    if _cn:
                        _so = board.get("debate_contract_signoffs") if isinstance(board.get("debate_contract_signoffs"), dict) else {}
                        _unsigned = []
                        for _a, _r in (("helper", "helper"), ("web_relay", "reviewer"), ("main", "executor")):
                            _conf = {str(x).strip() for x in (_so.get(_a) or [])}
                            if any(n not in _conf for n in _cn):
                                _unsigned.append(_r)
                        if _unsigned:
                            roles_txt = "contract sign-off missing from: " + ", ".join(_unsigned)
                    if roles_txt == "plan_hash mismatch":
                        _qgate = collab_blackboard.compute_debate_quality_gate(board)
                        if _qgate == "low_confidence":
                            _min_c, _ = collab_blackboard._debate_thresholds()
                            _confs = board.get("debate_actor_confidence") if isinstance(board.get("debate_actor_confidence"), dict) else {}
                            _low = []
                            for _a in ("web_relay", "helper", "main"):
                                try:
                                    _cv = float(_confs.get(_a))
                                except (TypeError, ValueError):
                                    _cv = 0.0
                                if _cv < _min_c:
                                    _low.append(f"{_a}={_cv:.2f}<{_min_c:.2f}")
                            roles_txt = f"quality gate low_confidence ({', '.join(_low) or 'below threshold'})"
                        elif _qgate != "ok":
                            roles_txt = f"quality gate {_qgate}"
                        else:
                            _conv = collab_blackboard.compute_debate_convergence(dict(board))
                            if _conv == "open_objections":
                                roles_txt = "open blocker/major objections"
                            elif _conv not in ("converged", "idle", "votes_pending"):
                                roles_txt = f"convergence gate {_conv}"
                except Exception:
                    pass
            ph = str(board.get("plan_hash") or "").strip()
            hash_arg = f" --plan-hash {ph}" if ph else ""
            return {
                "decision": "deny",
                "reason": (
                    f"Blocked file mutation while the pre-execution gate is '{plan_cons}' "
                    f"(plan_author={collab_blackboard.plan_author(board) or 'none'}, helper={hv}, reviewer={rv}, executor={ev}, plan_hash={ph or 'n/a'}; awaiting agree from: {roles_txt}). "
                    "STAY AUTONOMOUS: do NOT ask the user to reply/continue and do NOT idle - while the gate is closed keep "
                    "working read-only (verify cited lines, run tests) and submit your plan-vote below; file edits unlock "
                    "automatically once plan_consensus=approved. "
                    "Verify plan feasibility against the local repo, then run exactly one: "
                    f"`python -m frostbyte.cli plan-vote --sid {sid} --vote agree --stance accept --reasoning \"...\" --confidence 0.9{hash_arg}` "
                    "(only if helper=agree, reviewer=agree, and the plan is sound; reasoning must be your own non-empty analysis and "
                    "--confidence your calibrated certainty >=0.85 - a bare agree is rejected as incomplete while a debate is active) or "
                    f"`python -m frostbyte.cli plan-vote --sid {sid} --vote object --reason \"...\"{hash_arg}` to trigger a Reviewer revision round. "
                    "If the Reviewer keeps answering 'partially_resolved' on a blocker that needs local verification, do NOT loop revision rounds: "
                    "verify it yourself and respond with --response-to, or explicitly accept the risk via a --json DebateTurn payload "
                    "with responses[].disposition='accepted_risk' and a rationale."
                ),
            }
        pt = board.get("pending_web_task")
        if not isinstance(pt, dict) or str(pt.get("status") or "") != "running":
            return None
        pt_purpose = str(pt.get("purpose") or "")
        last_route = str(board.get("last_route") or "")
        if pt_purpose == "plan":
            pass
        elif last_route in ("web_relay", "hybrid_pack") and pt_purpose in ("qa", "hybrid_pack", "needs_context"):
            pass
        else:
            return None
        created = float(pt.get("created_at") or 0.0)
        if created > 0.0 and (time.time() - created) >= float(collab_blackboard.DEFAULT_PENDING_TASK_TTL_SECONDS):
            return None
        tid = str(pt.get("task_id") or "").strip()
        if tid and tid != "prespin_pending":
            try:
                t_rec = web_relay_store.load_task(tid)
            except Exception:
                t_rec = None
            if isinstance(t_rec, dict) and str(t_rec.get("status") or "") in ("failed", "error", "cancelled", "timed_out"):
                return None
            if isinstance(t_rec, dict) and str(t_rec.get("status") or "") == "completed" and bool(t_rec.get("collab_done", True)):
                return None
        return {
            "decision": "deny",
                "reason": (
                    "Blocked file mutation while the pre-execution gate is closed. "
                    "STAY AUTONOMOUS: keep doing read-only verification and cast your plan-vote; do NOT ask the user to reply. "
                    "If you have not authored a plan yet, propose one (--stance propose) - then edits unlock on your plan "
                    "once the challenger window closes; silence never blocks you."
                ),
        }
    except Exception:
        return None


def _plan_gate_instruction(sid: str, *, cdir: Any = None, plan_hash: str = "") -> str:
    """Build explicit 3-party vote status and conditional plan-vote guidance for Executor prompts."""
    if not sid or sid == "default":
        return ""
    try:
        from . import collab_blackboard

        board = collab_blackboard.load_blackboard(sid, base_dir=cdir) if cdir else collab_blackboard.load_blackboard(sid)
        cons = collab_blackboard.compute_plan_consensus(board)
        round_n = int(board.get("plan_negotiation_round") or 0)
        hv = str(board.get("helper_plan_vote") or "pending").strip().lower()
        rv = str(board.get("reviewer_plan_vote") or "pending").strip().lower()
        ev = str(board.get("executor_plan_vote") or "pending").strip().lower()
        ph = str(board.get("plan_hash") or plan_hash or "").strip()
        plan_author = collab_blackboard.plan_author(board)
        has_exec_plan = bool(collab_blackboard.executor_plan_entry(board))
        rounds = int(board.get("debate_challenge_rounds") or 0)
        max_rounds = collab_blackboard.max_challenge_rounds()
        board_status = str(board.get("debate_status") or "").strip().lower()
        if cons == "none" and round_n == 0 and not has_exec_plan and board_status in ("", "idle"):
            return ""
        if collab_blackboard.is_plan_approved(board):
            auth_note = (
                " (executor-authored plan; challenger window closed - recorded dissent is advisory)"
                if plan_author == "main" and not (hv == rv == "agree")
                else ""
            )
            return (
                f"Pre-Execution Gate: APPROVED{auth_note} (helper={hv}, reviewer={rv}, executor={ev}, plan_hash={ph or 'n/a'}). "
                "Write lock is OPEN: apply your plan and run its verification command."
            )
        object_note = str(board.get("plan_objection_note") or "").strip()
        note_sec = f" Latest objection: {object_note[:240]}" if object_note else ""
        hash_arg = f" --plan-hash {ph}" if ph else ""
        cc_names = [str(c.get("name") if isinstance(c, dict) else c).strip() for c in (board.get("debate_agreed_contract") or [])]
        cc_arg = "".join(f" --contract-confirmed {n}" for n in cc_names[:10] if n)
        cc_note = " and repeat --contract-confirmed for EVERY pinned contract name (accept without full contract confirmation keeps convergence held)" if cc_names and any(cc_names) else ""
        packet_txt = collab_blackboard.format_debate_packet(board, compact=True)
        packet_sec = f"\n{packet_txt}" if packet_txt else ""
        open_ids = [
            str(o.get("id") or "")
            for o in (board.get("plan_open_objections") or [])
            if isinstance(o, dict)
            and str(o.get("severity") or "") in ("blocker", "major")
            and str(o.get("status") or "open") not in collab_blackboard.DEBATE_CLOSED_OBJECTION_STATUSES
        ]
        response_args = "".join(f" --response-to {oid}" for oid in open_ids if oid)
        propose_sec = ""
        if not has_exec_plan:
            propose_sec = (
                "\nSTEP 1 - YOU ARE THE AUTHOR: no plan of record exists. Write the plan yourself "
                "(you are the only actor with live workspace truth) and register it:\n"
                f"`python -m frostbyte.cli plan-vote --sid {sid} --vote agree --stance propose --reason \"<the concrete change: files, symbols, mechanism>\" "
                "--reasoning \"<why this is correct, cite file:line you verified>\" "
                "--verify \"<exact command that proves it, e.g. python -m pytest -q>\" "
                "--confidence 0.9" + hash_arg + "`\n"
                "Then STOP editing and let challengers object; the write lock opens on your plan once their window closes.\n"
            )
        full_msg = (
            f"Pre-Execution Gate: ACTIVE (plan_author={plan_author or 'none'}, helper={hv}, reviewer={rv}, executor={ev}, "
            f"challenger_rounds={rounds}/{max_rounds}, consensus={cons}, plan_hash={ph or 'n/a'}).{note_sec}"
            f"{packet_sec}\n"
            "Do NOT edit files until this gate approves. Stay autonomous: verify read-only and submit your vote - "
            f"do NOT ask the user to reply or wait.{propose_sec}"
            "\nSTEP 2 - RESPOND TO CHALLENGERS (once your plan exists): run exactly one of:\n"
            f"- Accept your plan after folding or rejecting the dissent: `python -m frostbyte.cli plan-vote --sid {sid} --vote agree --stance accept "
            "--reasoning \"...\" --confidence 0.9" + hash_arg + response_args + cc_arg + "` "
            "(non-empty --reasoning required; --response-to for every open blocker/major objection; "
            "a bare agree with an unanswered objection stays held; for a RUNTIME claim use the --json path below "
            "with execution evidence instead of a bare --response-to)\n"
            f"- Reject/rewrite your plan: `python -m frostbyte.cli plan-vote --sid {sid} --vote object --stance counter --reason \"...\"" + hash_arg + "`\n"
            "- A runtime blocker can only be closed with EXECUTION evidence: respond via `--json '{...DebateTurn...}'` "
            "with responses[].disposition='resolved' AND evidence[].kind='test' or 'runtime_log' (you run the command). "
            "Reading a file does not close it (it stays partially_resolved). If it truly cannot be proven locally, "
            "close it explicitly with disposition='accepted_risk' + rationale - that is surfaced in the brief, not hidden.\n"
            "- Challengers cannot freeze you: their objections only hold inside the dissent window; silence, "
            "a degraded relay, or an exhausted challenge budget never blocks your writes.\n"
            "Never vote agree merely to open the write lock."
        )
        # Anti-flood: hash the complete rendered gate instruction (including votes,
        # round, objections, and packet) so unchanged repeated calls emit a compact
        # reminder instead of re-injecting ~2.2k chars of static STEP 1/STEP 2 text.
        import hashlib

        state_hash = hashlib.sha1(full_msg.encode("utf-8", errors="replace")).hexdigest()[:12]
        shown = False
        try:
            marker = Path(cdir) if cdir else collab_blackboard.resolve_collab_dir(None)
            marker = marker / f"gate_shown_{sid}.hash"
            shown = marker.exists() and marker.read_text(encoding="utf-8").strip() == state_hash
        except OSError:
            shown = False
        if shown:
            action_stance = "propose" if not has_exec_plan else "accept"
            # Keep the one rule that cannot be re-derived from the short line: how an
            # open runtime claim may be closed. Without it the executor latches onto
            # --response-to and the claim stays partially_resolved.
            close_hint = (
                " Runtime claim: --json evidence kind=test / accepted_risk." if open_ids else ""
            )
            return (
                f"Pre-Execution Gate: ACTIVE (h={hv}/r={rv}/e={ev}, {cons}, hash={ph or 'n/a'}).{note_sec} "
                "Gate unchanged since the last [FrostByte Debate Packet]; "
                f"`plan-vote --sid {sid} --vote agree --stance {action_stance}{hash_arg}{response_args}{cc_arg}`."
                f"{close_hint}"
            )
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(state_hash, encoding="utf-8")
        except OSError:
            pass
        return full_msg
    except Exception:
        return ""


def _maybe_redispatch_gate_hold(
    sid: str,
    *,
    cdir: Any = None,
    board: dict[str, Any],
    ws_cwd: Path | None = None,
    rdir: Path | None = None,
    mdir: Path | None = None,
) -> bool:
    """Quality gate held approval after unanimous votes: dispatch a targeted
    debate step immediately instead of waiting for the next poll/goal cycle.

    Throttled (45s) and skipped while a web task is already running, so repeated
    tool calls cannot storm the relay. The debate loop's scheduler routes the
    turn to the weakest actor (confidence/grounding/unverified claims).
    """
    from . import collab_blackboard, smart_router

    try:
        votes_agree = all(
            str(board.get(f"{r}_plan_vote") or "").strip().lower() == "agree"
            for r in ("helper", "reviewer", "executor")
        )
        if not votes_agree:
            return False
        pt = board.get("pending_web_task")
        if isinstance(pt, dict) and str(pt.get("status") or "") == "running":
            return False
        now = time.time()
        if now - float(board.get("debate_gate_redispatch_at") or 0.0) < 45.0:
            return False
        gate = str(board.get("debate_status") or "")
        # Idle deadline fuse: a gate-held session with no running step is only
        # evaluated here - past the budget deadline, dispatching more provider
        # turns would only burn budget. Fuse the debate (fail-closed) instead.
        if collab_blackboard.apply_debate_deadline_if_expired(board):
            collab_blackboard.update_blackboard(
                sid,
                {
                    "debate_status": "fused",
                    "debate_outcome_reason": "deadline_exceeded_idle",
                    "debate_waiting_for": "",
                    "plan_consensus": "rejected",
                    "approved_plan_hash": "",
                },
                base_dir=cdir,
            )
            collab_blackboard.add_advisory_note(
                sid,
                source="helper",
                purpose="plan",
                model="",
                text=(
                    "[FrostByte Quality Gate] Pre-execution debate stopped: budget deadline exceeded "
                    "before the quality gate was met. Plan NOT approved - write-lock stays closed. "
                    "Fix the remaining unverified claims/grounding, then start a new plan."
                ),
                ttl_sec=300.0,
                base_dir=cdir,
            )
            return False
        try:
            from . import debate_engine as _de

            _diag = _de.diagnose_debate_stall(board)
            if _diag.get("stalled") and _diag.get("recovery_action") == "fuse":
                _de.recover_debate_stall(sid, base_dir=cdir)
                return False
            if _diag.get("stalled") and _diag.get("recovery_action") == "reroute":
                _rec = _de.recover_debate_stall(sid, base_dir=cdir)
                if _rec.get("fused"):
                    return False
        except Exception:
            _diag = {}
        collab_blackboard.update_blackboard(sid, {"debate_gate_redispatch_at": now}, base_dir=cdir)
        rid_ws = smart_router.build_collab_relay_id(sid, workspace_cwd=str(ws_cwd)) if ws_cwd else sid
        _diag_hint = f" Stall diagnosis: {_diag.get('summary')}." if isinstance(_diag, dict) and _diag.get("stalled") else ""
        job = {
            "session_key": sid,
            "purpose": "plan",
            "prompt": (
                f"[FrostByte Quality Gate Hold | status={gate}] Continue the pre-execution debate: "
                f"the quality gate is unmet (confidence/grounding/unverified claims). Run targeted verification turns.{_diag_hint}"
            ),
            "model": "fast",
            "effort": "auto",
            "relay_id": rid_ws,
            "debate_enabled": True,
            "max_hops": 4,
            "max_hops_cap": 8,
            "max_loop_seconds": 150,
            "timeout": 90,
            "collab_dir": str(cdir) if cdir else None,
            "relay_dir": str(rdir) if rdir else None,
            "mitm_dir": str(mdir) if mdir else None,
            "cwd": str(ws_cwd) if ws_cwd else None,
        }
        try:
            collab_blackboard.set_pending_web_task(
                sid,
                task_id="prespin_pending",
                purpose="plan",
                model="fast",
                relay_id=rid_ws,
                prompt_preview=job["prompt"],
                hops_used=1,
                max_hops=4,
                status="running",
                base_dir=cdir,
            )
        except Exception:
            pass
        ok = bool(smart_router.trigger_collab_job_async(job, allow_subprocess=True))
        if not ok:
            try:
                collab_blackboard.clear_pending_web_task(sid, base_dir=cdir)
            except Exception:
                pass
        return ok
    except Exception:
        return False


def _check_git_commit_consensus_lock(sid: str, cmd: str) -> dict[str, Any] | None:
    """Block `git commit` when requires_post_review is active and 3-engineer consensus != approved."""
    if not sid or sid == "default" or not cmd or not re.search(r"\bgit\s+commit\b", cmd, re.IGNORECASE):
        return None
    try:
        from . import collab_blackboard

        cdir = collab_blackboard.resolve_collab_dir()
        bpath, _ = collab_blackboard._board_paths(sid, cdir)
        if not bpath.is_file():
            return None
        board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
        if (bool(board.get("requires_post_review")) or bool(board.get("modified_files"))) and collab_blackboard.compute_tri_consensus(board) != "approved":
            explicit_commit_with_exec_rev_ok = (
                bool(board.get("executor_verified"))
                and str(board.get("reviewer_signoff") or "").strip().lower() == "approved"
                and bool(re.search(r"\bcommit\b", str(board.get("goal_summary") or ""), re.IGNORECASE))
            )
            if not explicit_commit_with_exec_rev_ok:
                badge = collab_blackboard.format_consensus_badge(board)
                return {
                    "decision": "deny",
                    "reason": f"Blocked git commit: 3-engineer consensus is not approved yet ({badge}).",
                }
        # Definition of done: a session with actual work is not "done" until the
        # external verifier ran the tests (`frostbyte accept`). Confidence and
        # consensus alone are not evidence.
        has_work = bool(board.get("plan_hash")) or bool(board.get("modified_files")) or bool(
            board.get("requires_post_review")
        )
        if has_work and not str(board.get("accepted_at") or "").strip() and not bool(board.get("escalation_flag")):
            return {
                "decision": "deny",
                "reason": (
                    "Blocked git commit: definition of done not verified. Run "
                    f'`python -m frostbyte.cli accept --sid {sid} --tests-cmd "<your verify command>"` '
                    "(it executes the tests and records exit code). Only then does the session count as done."
                ),
            }
    except Exception:
        return None
    return None


def _record_session_edit_guard(
    cfg: Config,
    sid: str,
    *,
    file_paths: list[str] | None = None,
) -> None:
    if not sid or not cfg.guard_tool_loops:
        return
    path = _session_guard_cache_path(cfg, sid)
    state = _load_session_guard(path)
    state["last_edit_ts"] = time.time()
    state["ledger_offset"] = _ledger_byte_size(cfg.ledger_path)
    state["discovery_streak"] = 0
    state["discovery_calls"] = {}
    state["no_diff_tool_turns"] = 0
    _save_session_guard(path, state)
    try:
        from . import collab_blackboard

        cdir = collab_blackboard.resolve_collab_dir()
        bpath, _ = collab_blackboard._board_paths(sid, cdir)
        if bpath.is_file():
            cur = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            cur_cons = str(cur.get("consensus") or "none")
            patch_b: dict[str, Any] = {}
            if int(cur.get("no_diff_tool_turns") or 0) != 0:
                patch_b["no_diff_tool_turns"] = 0
            if file_paths:
                existing = [str(p) for p in (cur.get("modified_files") or []) if str(p).strip()]
                changed = False
                for fp in file_paths:
                    fps = str(fp).strip()
                    if fps and fps not in existing:
                        existing.append(fps)
                        changed = True
                if changed:
                    patch_b["modified_files"] = existing[-50:]
            if str(cur.get("last_route") or "") != "tools":
                patch_b["last_route"] = "tools"
            if not cur.get("requires_post_review"):
                patch_b["requires_post_review"] = True
            patch_b["executor_verified"] = False
            if cur.get("last_test_summary"):
                patch_b["last_test_summary"] = {}
            patch_b["reviewer_signoff"] = "pending"
            patch_b["helper_signoff"] = "pending"
            if cur_cons == "approved":
                patch_b["consensus"] = "pending"
                patch_b["approved_diff_hash"] = ""
                patch_b["review_round"] = 0
                patch_b["signoff_note"] = ""
            elif cur_cons in ("none", "error", "disputed"):
                patch_b["consensus"] = "pending"
            if patch_b:
                collab_blackboard.update_blackboard(sid, patch_b, base_dir=cdir)
    except Exception:
        pass


_CONSECUTIVE_DEDUP_EXEMPT_TOOLS = frozenset({"command_status", "fb_web_status"})
_NO_DIFF_EXEMPT_TOOLS = frozenset(
    {
        "command_status",
        "fb_web_status",
        "send_message",
        "manage_subagents",
        "manage_task",
        "invoke_subagent",
        "define_subagent",
        "ask_question",
        "update_steps",
        "update_focus",
        "fb_read_slices",
        "fb_batch_search",
        "fb_search",
        "fb_stats",
        "read_file",
        "view_file",
        "search_graph",
        "get_code_snippet",
        "get_file_outline",
        "query_graph",
        "trace_path",
        "check_index_coverage",
        "get_architecture",
        "list_projects",
        "index_status",
    }
)


def _is_subagent_payload(payload: dict[str, Any]) -> bool:
    for key in ("subagentId", "subagent_id", "parentConversationId", "parentTrajectoryId", "isSubagent", "is_subagent"):
        val = payload.get(key)
        if val:
            return True
    role = str(payload.get("agentType") or payload.get("agentRole") or payload.get("subagent") or "").strip().lower()
    return bool(role and role not in ("main", "executor", "primary"))


def _resolve_tool_cwd(payload: dict[str, Any], args: dict[str, Any], sid: str) -> Path | None:
    candidates: list[str] = []
    for key in ("cwd", "Cwd"):
        val = args.get(key) or payload.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    for key in ("workspacePaths", "workspace_paths", "workspaceRoots", "workspace_roots"):
        vals = payload.get(key)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, str) and item.strip():
                    candidates.append(item.strip())
    for c in candidates:
        try:
            p = Path(c).expanduser()
            if p.is_dir():
                return p
        except OSError:
            continue
    if sid:
        try:
            from . import collab_blackboard

            cdir = collab_blackboard.resolve_collab_dir()
            bpath, _ = collab_blackboard._board_paths(sid, cdir)
            if bpath.is_file():
                board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                ws = str(board.get("workspace_cwd") or "").strip()
                if ws:
                    p = Path(ws).expanduser()
                    if p.is_dir():
                        return p
        except Exception:
            pass
    return None


def _mcp_inner_tool_and_args(tool_name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Resolve the effective MCP tool/arguments from `call_mcp_tool` wrappers."""
    eff_name = str(tool_name or "").strip().strip("\"'")
    eff_args = args
    if eff_name in ("call_mcp_tool", "mcp_call_tool", "invoke_mcp_tool"):
        eff_name = str(args.get("ToolName") or args.get("tool_name") or "").strip().strip("\"'")
        raw_args = args.get("Arguments")
        if raw_args is None:
            raw_args = args.get("arguments")
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except Exception:
                parsed = {}
            eff_args = parsed if isinstance(parsed, dict) else {}
        elif isinstance(raw_args, dict):
            eff_args = raw_args
    return eff_name, eff_args


def _is_readonly_mcp_tool_call(tool_name: str, args: dict[str, Any]) -> bool:
    """Return True for MCP read tools and safe read-only `fb_execute` Python snippets."""
    eff_name, eff_args = _mcp_inner_tool_and_args(tool_name, args)
    if eff_name in _READONLY_MCP_TOOL_NAMES:
        return True
    if eff_name == "fb_execute":
        code = str(eff_args.get("code") or eff_args.get("Code") or "").strip()
        return bool(code) and not _PY_MUTATION_RE.search(code)
    return False


def _check_consecutive_tool_and_diff_circuit(
    cfg: Config,
    *,
    sid: str,
    tool_name: str,
    args: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    """Block back-to-back identical tool calls and cap consecutive tool turns without a diff change."""
    if not cfg.guard_tool_loops or not sid:
        return None
    path = _session_guard_cache_path(cfg, sid)
    state = _load_session_guard(path)
    compact_ts = _get_compaction_epoch_ts(cfg)
    raw_sig = f"{tool_name}::{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
    sig = hashlib.sha256(raw_sig.encode("utf-8", errors="replace")).hexdigest()

    if tool_name not in _CONSECUTIVE_DEDUP_EXEMPT_TOOLS and not (
        tool_name == "run_command"
        or tool_name in _DISCOVERY_TOOL_NAMES
        or tool_name in _READ_TOOL_NAMES
        or tool_name in _MCP_DISCOVERY_DEDUP_ONLY
    ):
        prev_sig = str(state.get("last_tool_sig") or "")
        prev_epoch = float(state.get("last_tool_sig_epoch", 0.0) or 0.0)
        if prev_sig and prev_sig == sig and prev_epoch >= compact_ts:
            return {
                "decision": "deny",
                "reason": (
                    f"Blocked consecutive identical tool call (`{tool_name}` with identical arguments). "
                    "Do not repeat the exact same call back-to-back; reuse prior output, change arguments, or pivot."
                ),
            }

    is_write_tool = (tool_name in _WRITE_TOOL_NAMES) or (tool_name == "fb_apply_edits" and not args.get("dry_run"))
    is_exempt_poll = tool_name in _CONSECUTIVE_DEDUP_EXEMPT_TOOLS
    cmd_str = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "").strip() if tool_name == "run_command" else ""
    is_publish_cmd = bool(
        cmd_str
        and re.search(
            r"(?i)\b(?:git\s+(?:add|commit|push)|frostbyte(?:\.cli)?\s+(?:install-plugin|plan-vote))\b",
            cmd_str,
        )
    )
    is_verify_cmd = bool(
        cmd_str
        and re.search(
            r"(?i)\b(?:pytest|unittest|frostbyte(?:\.cli)?\s+(?:doctor|checks)|node\s+--check)\b",
            cmd_str,
        )
    )
    is_readonly_git_cmd = bool(
        cmd_str
        and re.match(
            r"^\s*git(?:\s+-C\s+(?:\"[^\"]+\"|'[^']+'|\S+))?\s+(?:(?:status|diff|log|show)\b|branch(?:\s+(?:--list|-a|-r|-v|-vv|--all|--show-current|--merged|--no-merged))*\s*$)",
            cmd_str,
            re.IGNORECASE,
        )
        and not re.search(r"[|&;<>`$\n]|&&|\|\|", cmd_str)
    )
    is_introspect_cmd = bool(
        cmd_str
        and re.match(r"^\s*(?:python(?:\d+(?:\.\d+)?)?|py)\s+-c\b", cmd_str, re.IGNORECASE)
        and not _PY_MUTATION_RE.search(cmd_str)
    )
    is_no_diff_exempt = is_exempt_poll or (tool_name in _NO_DIFF_EXEMPT_TOOLS) or _is_subagent_payload(payload) or is_publish_cmd
    ws_path = _resolve_tool_cwd(payload, args, sid)
    diff_hash = ""
    if ws_path is not None:
        try:
            from . import smart_router

            diff_hash = smart_router.compute_git_diff_hash(ws_path)
        except Exception:
            diff_hash = ""

    raw_step = payload.get("stepIdx")
    cur_step = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else None
    prev_step = state.get("last_tool_step")
    replayed_step = (
        cur_step is not None
        and isinstance(prev_step, int)
        and cur_step <= prev_step
    )

    board_for_guard: dict[str, Any] | None = None
    try:
        from . import collab_blackboard

        cdir = collab_blackboard.resolve_collab_dir()
        bpath, _ = collab_blackboard._board_paths(sid, cdir)
        if bpath.is_file():
            board_for_guard = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            cur_marker = f"{board_for_guard.get('last_user_step') or ''}::{board_for_guard.get('goal_summary') or ''}"
            if cur_marker != "::" and cur_marker != str(state.get("last_user_marker") or ""):
                state["no_diff_tool_turns"] = 0
                state["last_user_marker"] = cur_marker
    except Exception:
        board_for_guard = None

    readonly_goal = False
    if board_for_guard is not None:
        goal_blob = f"{board_for_guard.get('goal_summary') or ''} {board_for_guard.get('primary_goal') or ''}"
        readonly_goal = bool(_READONLY_GOAL_CONSTRAINT_RE.search(goal_blob))
    is_readonly_mcp = _is_readonly_mcp_tool_call(tool_name, args)
    is_circuit_exempt = (
        is_no_diff_exempt
        or is_verify_cmd
        or is_readonly_git_cmd
        or is_introspect_cmd
        or is_readonly_mcp
        or (readonly_goal and not is_write_tool)
    )

    if not is_write_tool and not is_no_diff_exempt and not replayed_step and board_for_guard is not None:
        try:
            from . import collab_blackboard

            goal_txt = str(board_for_guard.get("goal_summary") or "")
            allow_verify_audit = bool(
                re.search(r"(?i)\b(?:audit|bukti|verify|verifikasi|test|pytest|doctor|restart|inspect|cek)\b", goal_txt)
            ) and (is_verify_cmd or bool(re.match(r"^\s*(?:python(?:\d+(?:\.\d+)?)?|py)\s+-c\b", cmd_str, re.IGNORECASE)))
            if (
                not allow_verify_audit
                and str(board_for_guard.get("last_route") or "") == "tools"
                and bool(board_for_guard.get("task_active"))
                and collab_blackboard.is_diff_approved(board_for_guard, diff_hash)
            ):
                return {
                    "decision": "deny",
                    "reason": (
                        "[FrostByte Terminal Gate | LGTM Approved] Stage-2 Review already approved this diff "
                        "(consensus=approved). Stop calling tools and present your final answer to the user."
                    ),
                }
        except Exception:
            pass

    # While the pre-execution gate is CLOSED a zero-diff is the DESIGNED state
    # (writes are denied until consensus) - the no-diff breaker must not fire
    # and must not push the model toward "report the blocker to the user".
    gate_closed_now = False
    if board_for_guard is not None:
        try:
            from . import collab_blackboard as _cb

            _live_g = (
                str(board_for_guard.get("debate_status") or "").strip().lower()
                in _cb.DEBATE_ACTIVE_STATUSES
                or bool(board_for_guard.get("plan_debate_log"))
            )
            gate_closed_now = _live_g and not _cb.is_plan_approved(board_for_guard)
        except Exception:
            gate_closed_now = False

    if is_write_tool or replayed_step or ws_path is None:
        state["no_diff_tool_turns"] = 0
        if diff_hash:
            state["last_diff_hash"] = diff_hash
    elif gate_closed_now:
        state["no_diff_tool_turns"] = 0
    elif not is_circuit_exempt:
        prev_hash = str(state.get("last_diff_hash") or "")
        if diff_hash and diff_hash != prev_hash:
            state["no_diff_tool_turns"] = 0
            state["last_diff_hash"] = diff_hash
        else:
            no_diff_turns = int(state.get("no_diff_tool_turns", 0) or 0) + 1
            state["no_diff_tool_turns"] = no_diff_turns
            max_turns = int(getattr(cfg, "guard_max_no_diff_turns", 16) or 0)
            if max_turns > 0 and no_diff_turns >= max_turns:
                _save_session_guard(path, state)
                return {
                    "decision": "deny",
                    "reason": (
                        f"Circuit breaker: {no_diff_turns} consecutive tool turns without any working tree diff change "
                        f"(limit={max_turns}). Stop looping, summarize current findings, or report the blocker."
                    ),
                }

    raw_step = payload.get("stepIdx")
    cur_step = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else None
    state["prev_tool_step"] = state.get("last_tool_step")
    state["last_tool_step"] = cur_step
    state["prev_tool_sig"] = str(state.get("last_tool_sig") or "")
    state["prev_tool_sig_epoch"] = float(state.get("last_tool_sig_epoch", 0.0) or 0.0)
    state["last_tool_sig"] = sig
    state["last_tool_sig_epoch"] = compact_ts
    _save_session_guard(path, state)
    try:
        from . import collab_blackboard

        cdir = collab_blackboard.resolve_collab_dir()
        bpath, _ = collab_blackboard._board_paths(sid, cdir)
        if bpath.is_file():
            board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            updates: dict[str, Any] = {
                "no_diff_tool_turns": int(state.get("no_diff_tool_turns", 0) or 0),
            }
            if diff_hash:
                updates["last_observed_diff_hash"] = diff_hash
            baseline_hash = str(board.get("baseline_diff_hash") or "")
            live_diff = bool(diff_hash) and diff_hash != baseline_hash
            has_modified = bool(board.get("modified_files"))
            pending_task = board.get("pending_web_task")
            review_pending = bool(board.get("requires_post_review")) and (
                str(board.get("consensus") or "") == "pending"
                or (
                    isinstance(pending_task, dict)
                    and pending_task.get("purpose") == "post_fix_review"
                    and str(pending_task.get("status") or "running") == "running"
                )
            )
            review_pending_with_diff = bool(review_pending and (live_diff or has_modified))
            updates["task_active"] = bool(live_diff or has_modified or review_pending_with_diff)
            collab_blackboard.update_blackboard(sid, updates, base_dir=cdir)
    except Exception:
        pass
    return None


def _reset_discovery_streak(cfg: Config, sid: str) -> None:
    if not sid or not cfg.guard_tool_loops:
        return
    path = _session_guard_cache_path(cfg, sid)
    if not path.is_file():
        return
    state = _load_session_guard(path)
    if state.get("discovery_streak", 0) > 0:
        state["discovery_streak"] = 0
        _save_session_guard(path, state)


def _check_discovery_guard(
    cfg: Config,
    *,
    sid: str,
    tool_name: str,
    args: dict[str, Any],
    step_idx: int | None,
    count_streak: bool = True,
) -> dict[str, Any] | None:
    if not cfg.guard_tool_loops or not sid:
        return None
    path = _session_guard_cache_path(cfg, sid)
    state = _load_session_guard(path)
    now = time.time()
    compact_ts = _get_compaction_epoch_ts(cfg)
    last_edit_ts = float(state.get("last_edit_ts", 0.0) or 0.0)
    calls: dict[str, dict[str, Any]] = state["discovery_calls"]
    key = f"{tool_name}::{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
    prev = calls.get(key)
    warned_once = False
    retry_allows = 0
    if isinstance(prev, dict):
        prev_ts = float(prev.get("ts", 0.0) or 0.0)
        prev_step = prev.get("step_idx")
        prev_epoch = float(prev.get("compact_epoch", 0.0) or 0.0)
        same_epoch = prev_epoch >= compact_ts
        after_edit = prev_ts >= last_edit_ts
        within_ttl = cfg.guard_session_ttl_seconds <= 0 or (now - prev_ts) <= cfg.guard_session_ttl_seconds
        within_step = (
            step_idx is None
            or not isinstance(prev_step, int)
            or (step_idx - prev_step) <= _SESSION_READ_MAX_STEP_GAP
        )
        if same_epoch and after_edit and within_ttl and within_step:
            if not prev.get("warned_once"):
                prev["warned_once"] = True
                prev["ts"] = now
                prev["step_idx"] = step_idx
                _save_session_guard(path, state)
                return {
                    "decision": "deny",
                    "reason": (
                        f"Duplicate {tool_name} call unchanged since earlier in this session; "
                        "reuse prior output or switch to codebase-memory-mcp (`get_architecture`/`search_graph`) or `frostbyte map`."
                    ),
                }
            prev_retries = int(prev.get("retry_allows", 0) or 0)
            if prev_retries >= 1:
                return {
                    "decision": "deny",
                    "reason": (
                        f"Blocked repeated unchanged {tool_name} call (already retried after warning). "
                        "Reuse prior output or edit a target file first."
                    ),
                }
            warned_once = True
            retry_allows = prev_retries + 1

    streak = int(state.get("discovery_streak", 0) or 0)
    if count_streak:
        streak += 1
        if streak > cfg.guard_discovery_burst:
            _save_session_guard(path, state)
            return {
                "decision": "deny",
                "reason": (
                    f"Discovery burst limit ({cfg.guard_discovery_burst}+ consecutive search/list calls without edits or commands). "
                    "Use codebase-memory-mcp (`get_architecture`/`search_graph`/`get_file_outline`) or `frostbyte map` / `frostbyte refs` to locate targets in 1 step."
                ),
            }
    calls[key] = {
        "ts": now,
        "step_idx": step_idx,
        "compact_epoch": compact_ts,
        "warned_once": warned_once,
        "retry_allows": retry_allows,
    }
    state["discovery_streak"] = streak
    _save_session_guard(path, state)
    return None


def _quote_cmd_token(token: str) -> str:
    if " " not in token:
        return token
    return f'"{token}"'


def resolve_runner_prefix(runner_override: str | None = None) -> str:
    """Resolve invocation prefix for `frostbyte exec` in overwritten CommandLine."""
    if runner_override:
        return runner_override
    found = shutil.which("frostbyte")
    if found:
        return "frostbyte"
    exe = sys.executable
    cli_script = os.environ.get("FROSTBYTE_CLI_SCRIPT", "").strip()
    if cli_script and Path(cli_script).is_file():
        exe_tok = _quote_cmd_token(exe)
        script_tok = _quote_cmd_token(cli_script)
        if os.name == "nt" and exe_tok.startswith('"'):
            return f"& {exe_tok} {script_tok}"
        return f"{exe_tok} {script_tok}"
    if " " in exe:
        if os.name == "nt":
            return f'& "{exe}" -m frostbyte'
        return f'"{exe}" -m frostbyte'
    return f"{exe} -m frostbyte"


def should_skip_command(cmd: str, args: dict[str, Any]) -> bool:
    """Return True if the command must not be wrapped by frostbyte."""
    if args.get("RunPersistent"):
        return True
    stripped = cmd.strip()
    if not stripped:
        return True
    if _SKIP_CMD_RE.match(stripped) or _INTERACTIVE_FLAG_RE.search(stripped):
        return True
    return False


def _count_file_lines_up_to(path: Path, limit: int) -> int | None:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            count = 0
            for _ in fh:
                count += 1
                if count > limit:
                    return count
            return count
    except OSError:
        return None


def _file_byte_size(path: Path) -> int | None:
    """Return file size in bytes, or None if inaccessible."""
    try:
        if not path.is_file():
            return None
        return path.stat().st_size
    except OSError:
        return None


def _slice_byte_size_up_to(
    path: Path,
    start_line: int,
    end_line: int,
    limit_bytes: int,
) -> int | None:
    """Return byte size of 1-based [start_line, end_line] up to limit_bytes + 1."""
    try:
        if not path.is_file():
            return None
        total = 0
        with path.open("rb") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                if lineno < start_line:
                    continue
                if lineno > end_line:
                    break
                total += len(raw_line)
                if total > limit_bytes:
                    return total
        return total
    except OSError:
        return None


_SHELL_DUMP_VERBS = {"cat", "type", "get-content", "gc", "bat"}
_SHELL_BOUNDED_FLAGS = {"-head", "-tail", "-first", "-last", "-totalcount", "-readcount"}
_SHELL_VALUE_FLAGS = {"-encoding", "-delimiter", "-wait"}


def _has_unquoted_shell_meta(cmd: str) -> bool:
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "`":
            return True
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in {"|", ">", "<", ";", "&"}:
                return True
            if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                return True
        i += 1
    return False


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and ((token[0] == '"' and token[-1] == '"') or (token[0] == "'" and token[-1] == "'")):
        return token[1:-1]
    return token


def _effective_auto_slice_read(cfg: Config) -> bool:
    if not cfg.guard_auto_slice_read:
        return False
    shaping_path = cfg.data_dir / "mitm" / "shaping_config.json"
    if shaping_path.is_file():
        try:
            raw = json.loads(shaping_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if raw.get("frostshield_enabled") is False:
                    return False
                if isinstance(raw.get("frostshield_auto_slice_read"), bool):
                    return raw["frostshield_auto_slice_read"]
        except Exception:
            pass
    return True


def _build_read_guard_hint(cfg: Config, abs_path: str, suffix: str) -> str:
    if suffix in _DATA_LOG_SUFFIXES:
        return (
            f'Run `frostbyte read "{abs_path}"` via run_command first for condensed summary/#TABLE, '
            f'or `frostbyte read "{abs_path}" --start 1 --end 120` '
            f"(only use StartLine/EndLine <= {cfg.guard_read_max_lines} for exact edits)."
        )
    if suffix in _CODE_SUFFIXES and cfg.prefer_codebase_memory:
        return (
            f'Use codebase-memory-mcp (`get_file_outline` / `get_code_snippet` / `search_graph`) first if indexed; '
            f'otherwise run `frostbyte read "{abs_path}" --outline` via run_command, '
            f'then `frostbyte read "{abs_path}" --symbol <name>` '
            f"(only use StartLine/EndLine <= {cfg.guard_read_max_lines} for exact edits)."
        )
    return (
        f'Run `frostbyte read "{abs_path}" --outline` via run_command first, '
        f'then `frostbyte read "{abs_path}" --symbol <name>` '
        f"(only use StartLine/EndLine <= {cfg.guard_read_max_lines} for exact edits)."
    )


def _split_shell_statements(cmd: str) -> list[str]:
    """Split shell command into independent statements on unquoted newlines, `;`, `&&`, or `||`."""
    stmts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif not in_single and not in_double:
            if ch in {"\n", "\r", ";"}:
                part = "".join(buf).strip()
                if part:
                    stmts.append(part)
                buf.clear()
                i += 1
                continue
            if i + 1 < n and cmd[i : i + 2] in {"&&", "||"}:
                part = "".join(buf).strip()
                if part:
                    stmts.append(part)
                buf.clear()
                i += 2
                continue
            buf.append(ch)
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def _is_bounded_shell_file_slice(cmd: str, max_lines: int) -> bool:
    """Return True for single-statement bounded file-slice reads that must stay lossless."""
    stripped = cmd.strip()
    if not stripped or "\n" in stripped or "\r" in stripped:
        return False
    # Reject top-level command chaining or output redirection (ignore `;` inside PowerShell `{ ... }` scriptblocks)
    in_single = False
    in_double = False
    escaped = False
    brace_depth = 0
    n = len(stripped)
    for idx, ch in enumerate(stripped):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if not in_single and not in_double:
            if ch == "{":
                brace_depth += 1
            elif ch == "}" and brace_depth > 0:
                brace_depth -= 1
            elif ch in {">", "<"}:
                return False
            elif ch == ";" and brace_depth == 0:
                return False
            elif ch in {"&", "|"} and idx + 1 < n and stripped[idx + 1] == ch:
                return False

    # PowerShell slice: (Get-Content 'path')[415..475] (optionally piped to ForEach-Object/Select-Object)
    ps_slice = re.match(
        r"^\s*\(\s*(?:get-content|gc|type|cat)\b.+\)\s*\[\s*(\d+)\s*\.\.\s*(\d+)\s*\]"
        r"(?:\s*\|\s*(?:foreach-object|foreach|%|select-object|select)\b.*)?\s*$",
        stripped,
        re.IGNORECASE,
    )
    if ps_slice:
        start_i = int(ps_slice.group(1))
        end_i = int(ps_slice.group(2))
        return end_i >= start_i and (end_i - start_i + 1) <= max_lines

    # POSIX sed -n 'a,bp' <file>
    sed_slice = re.match(
        r"""^\s*sed\s+-n\s+['"]?(\d+)\s*,\s*(\d+)p['"]?\s+\S+""",
        stripped,
        re.IGNORECASE,
    )
    if sed_slice:
        start_i = int(sed_slice.group(1))
        end_i = int(sed_slice.group(2))
        return end_i >= start_i and (end_i - start_i + 1) <= max_lines

    # Unpiped bounded Get-Content / head / tail (with -TotalCount / -Head / -Tail / -n <= max_lines)
    if "|" not in stripped:
        try:
            raw_tokens = shlex.split(stripped, posix=False)
        except ValueError:
            raw_tokens = []
        if len(raw_tokens) >= 2:
            verb = _strip_outer_quotes(raw_tokens[0]).lower()
            if verb.endswith(".exe"):
                verb = verb[:-4]
            if verb in (_SHELL_DUMP_VERBS | {"head", "tail"}):
                lower_tokens = [_strip_outer_quotes(t).lower() for t in raw_tokens[1:]]
                for i, tok in enumerate(lower_tokens):
                    flag, sep, inline_val = tok.partition(":")
                    if flag not in _SHELL_BOUNDED_FLAGS and not (
                        verb in {"head", "tail"} and (flag in {"-n", "--lines"} or tok.startswith("--lines="))
                    ):
                        if verb in {"head", "tail"} and re.fullmatch(r"-\d+", tok):
                            if int(tok[1:]) <= max_lines:
                                return True
                        continue
                    if tok.startswith("--lines="):
                        val_str = tok.split("=", 1)[1]
                    else:
                        val_str = inline_val if sep else (lower_tokens[i + 1] if i + 1 < len(lower_tokens) else "")
                    if val_str.isdigit() and int(val_str) <= max_lines:
                        return True
    return False


def _is_bounded_shell_dump(lower_tokens: list[str], max_lines: int) -> bool:
    for idx, tok in enumerate(lower_tokens):
        flag, sep, inline_val = tok.partition(":")
        if flag not in _SHELL_BOUNDED_FLAGS:
            continue
        val_str = inline_val if sep else (lower_tokens[idx + 1] if idx + 1 < len(lower_tokens) else "")
        if val_str.isdigit():
            if int(val_str) <= max_lines:
                return True
            continue
        return True
    return False


def _check_single_shell_read_bypass(cfg: Config, stmt: str, cwd: str = "") -> dict[str, Any] | None:
    """Check one unchained shell statement for unbounded file dumps."""
    stripped = stmt.strip()
    if not stripped or _has_unquoted_shell_meta(stripped):
        return None
    try:
        raw_tokens = shlex.split(stripped, posix=False)
    except ValueError:
        return None
    if len(raw_tokens) < 2:
        return None

    verb = _strip_outer_quotes(raw_tokens[0]).lower()
    if verb.endswith(".exe"):
        verb = verb[:-4]
    if verb not in _SHELL_DUMP_VERBS:
        return None

    lower_tokens = [_strip_outer_quotes(t).lower() for t in raw_tokens[1:]]
    if _is_bounded_shell_dump(lower_tokens, cfg.guard_read_max_lines):
        return None

    candidates: list[str] = []
    skip_next = False
    for raw_tok in raw_tokens[1:]:
        tok = _strip_outer_quotes(raw_tok)
        if skip_next:
            skip_next = False
            continue
        if not tok:
            continue
        low = tok.lower()
        if low in _SHELL_VALUE_FLAGS or low in _SHELL_BOUNDED_FLAGS:
            skip_next = True
            continue
        if low.startswith(("-path:", "-literalpath:")):
            val = tok.split(":", 1)[1]
            if val:
                candidates.append(_strip_outer_quotes(val))
            continue
        if tok.startswith("-"):
            continue
        candidates.append(tok)

    if not candidates:
        return None

    base_dir = Path(cwd).expanduser() if cwd.strip() else None
    for cand in candidates:
        if "*" in cand or "?" in cand or cand.lower() in {"nul", "/dev/null"}:
            continue
        p = Path(cand).expanduser()
        if not p.is_absolute() and base_dir is not None:
            p = base_dir / p
        try:
            if not p.is_file():
                continue
        except OSError:
            continue
        suffix = p.suffix.lower()
        if suffix in _NON_TEXT_SUFFIXES:
            continue
        line_count = _count_file_lines_up_to(p, cfg.guard_read_max_lines)
        byte_size = _file_byte_size(p)
        exceeds_lines = line_count is not None and line_count > cfg.guard_read_max_lines
        exceeds_bytes = byte_size is not None and byte_size > cfg.guard_read_max_bytes
        if exceeds_lines or exceeds_bytes:
            reason_prefix = (
                f"Shell file dump blocked (`{verb}` on file exceeding {cfg.guard_read_max_lines} lines)."
                if exceeds_lines
                else f"Shell file dump blocked (`{verb}` on file exceeding {cfg.guard_read_max_bytes} bytes: {byte_size} bytes)."
            )
            hint = _build_read_guard_hint(cfg, str(p), suffix)
            return {
                "decision": "deny",
                "reason": f"{reason_prefix} {hint}",
            }
    return None


_DESTRUCTIVE_GIT_RESET_RE = re.compile(
    r"^\s*(?:git(?:\.exe)?)(?:\s+-C\s+\S+)*\s+reset\b.*\s--hard\b",
    re.IGNORECASE,
)
_DESTRUCTIVE_GIT_CLEAN_RE = re.compile(
    r"^\s*(?:git(?:\.exe)?)(?:\s+-C\s+\S+)*\s+clean\b(?=.*(?:\s-[a-zA-Z]*f|\s--force\b))",
    re.IGNORECASE,
)
_GIT_DRY_RUN_RE = re.compile(r"(?:^|\s)(?:--dry-run|-[a-zA-Z]*n[a-zA-Z]*)(?:\s|$)")
_DESTRUCTIVE_GIT_PUSH_RE = re.compile(
    r"^\s*(?:git(?:\.exe)?)(?:\s+-C\s+\S+)*\s+push\b(?=.*(?:\s--force(?:-with-lease)?\b|\s-[a-zA-Z]*f\b))",
    re.IGNORECASE,
)
_DESTRUCTIVE_WIPE_RE = re.compile(
    r"^\s*(?:(?:rm|Remove-Item|ri)\b(?=.*(?:\s-[a-zA-Z]*r[a-zA-Z]*f|\s-[a-zA-Z]*f[a-zA-Z]*r|\s-Recurse\b.*\s-Force\b|\s-Force\b.*\s-Recurse\b)).*\s(?:['\"]?(?:/|~|\.\.?|\*|[a-zA-Z]:[/\\]?|\.[\\/]\*)['\"]?)(?:\s|$))",
    re.IGNORECASE,
)


def _check_destructive_command(cfg: Config, cmd: str) -> dict[str, Any] | None:
    """Block destructive/irreversible shell commands unless explicitly bypassed."""
    if not cfg.guard_destructive or not cmd.strip():
        return None
    for stmt in _split_shell_statements(cmd):
        s = stmt.strip()
        if not s or _SKIP_CMD_RE.match(s):
            continue
        label = ""
        if _DESTRUCTIVE_GIT_RESET_RE.match(s):
            label = "git reset --hard"
        elif _DESTRUCTIVE_GIT_CLEAN_RE.match(s) and not _GIT_DRY_RUN_RE.search(s):
            label = "git clean -f"
        elif _DESTRUCTIVE_GIT_PUSH_RE.match(s):
            label = "git push --force"
        elif _DESTRUCTIVE_WIPE_RE.match(s):
            label = "recursive force delete on root/workspace"
        if label:
            return {
                "decision": "deny",
                "reason": (
                    f"Blocked destructive command (`{label}`) by frostbyte safety guard. "
                    "Ask the user for explicit confirmation first; once approved, run via `frostbyte bypass -- <cmd>`."
                ),
            }
    return None


def _check_shell_read_bypass(cfg: Config, cmd: str, cwd: str = "") -> dict[str, Any] | None:
    """Block unbounded full-file shell dumps (cat/type/Get-Content) on oversized files."""
    if not cfg.guard_reads or not cmd.strip():
        return None
    cur_cwd = cwd
    for stmt in _split_shell_statements(cmd):
        try:
            toks = shlex.split(stmt, posix=False)
        except ValueError:
            toks = []
        if toks and _strip_outer_quotes(toks[0]).lower() in {"cd", "set-location", "sl"}:
            target = next(
                (_strip_outer_quotes(t) for t in toks[1:] if _strip_outer_quotes(t).lower() not in {"/d", "-path"}),
                "",
            )
            if target:
                p = Path(target).expanduser()
                if not p.is_absolute() and cur_cwd.strip():
                    p = Path(cur_cwd).expanduser() / p
                cur_cwd = str(p)
            continue
        decision = _check_single_shell_read_bypass(cfg, stmt, cwd=cur_cwd)
        if decision is not None:
            return decision
    return None


def _process_codex_pre_tool_use(
    payload: dict[str, Any],
    *,
    config: Config,
    runner_prefix: str | None = None,
) -> dict[str, Any]:
    event_name = str(payload.get("hook_event_name") or "").strip()
    if event_name and event_name != "PreToolUse":
        return {}
    raw_tool_name = str(payload.get("tool_name") or "").strip()
    tool_input = payload.get("tool_input")
    if not raw_tool_name or not isinstance(tool_input, dict):
        return {}

    is_shell = raw_tool_name.lower() in _CODEX_SHELL_TOOL_NAMES
    cmd_key = "command" if "command" in tool_input else ("cmd" if "cmd" in tool_input else "command")
    if is_shell:
        cmd_val = str(tool_input.get(cmd_key) or "")
        cwd_val = str(tool_input.get("workdir") or payload.get("cwd") or "")
        mapped_name = "run_command"
        mapped_args: dict[str, Any] = {"CommandLine": cmd_val}
        if cwd_val:
            mapped_args["Cwd"] = cwd_val
    else:
        mapped_name = raw_tool_name
        mapped_args = dict(tool_input)

    inner_payload: dict[str, Any] = {
        "hookEventName": "PreToolUse",
        "conversationId": str(payload.get("session_id") or ""),
        "toolCall": {"name": mapped_name, "args": mapped_args},
    }
    res = process_hook_payload(inner_payload, config=config, runner_prefix=runner_prefix)
    decision = res.get("decision")
    if decision == "deny":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": str(res.get("reason") or "Blocked by frostbyte guard."),
            }
        }
    overwrite = res.get("overwrite")
    if is_shell and isinstance(overwrite, dict) and isinstance(overwrite.get("CommandLine"), str):
        updated_input = dict(tool_input)
        updated_input[cmd_key] = overwrite["CommandLine"]
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": updated_input,
            }
        }
    return {}


def process_hook_payload(
    payload: dict[str, Any],
    *,
    config: Config | None = None,
    runner_prefix: str | None = None,
) -> dict[str, Any]:
    """Evaluate a PreToolUse JSON payload and return a compliant hook decision."""
    cfg = config or Config.from_env()
    if _is_codex_hook_payload(payload):
        if cfg.bypass:
            return {}
        return _process_codex_pre_tool_use(payload, config=cfg, runner_prefix=runner_prefix)
    if cfg.bypass:
        return {"decision": "allow"}

    event_name = payload.get("hookEventName")
    if event_name and event_name != "PreToolUse":
        return {"decision": "allow"}

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {"decision": "allow"}

    raw_tool_name = str(tool_call.get("name", ""))
    raw_args = tool_call.get("args")
    if not isinstance(raw_args, dict):
        return {"decision": "allow"}

    tool_name, args, is_mcp = _unwrap_tool_call(raw_tool_name, raw_args)
    sid = _valid_session_id(payload)
    raw_step = payload.get("stepIdx")
    step_idx = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else None

    circuit_decision = _check_consecutive_tool_and_diff_circuit(
        cfg,
        sid=sid,
        tool_name=tool_name,
        args=args,
        payload=payload,
    )
    if circuit_decision is not None:
        return circuit_decision

    if is_mcp and tool_name in _MCP_SHELL_EXEC_NAMES:
        _reset_discovery_streak(cfg, sid)
        if tool_name in {"ctx_execute", "fb_execute"}:
            lang = str(args.get("language") or "shell").strip().lower()
            if lang in {"shell", "sh", "bash", "powershell", "pwsh", "cmd", ""}:
                code = str(args.get("code", ""))
                if code and not _INTERACTIVE_FLAG_RE.search(code):
                    destructive_decision = _check_destructive_command(cfg, code)
                    if destructive_decision is not None:
                        return destructive_decision
                    shell_read_decision = _check_shell_read_bypass(cfg, code)
                    if shell_read_decision is not None:
                        return shell_read_decision
        elif tool_name in {"ctx_batch", "fb_batch"}:
            cmds = args.get("commands")
            if isinstance(cmds, list):
                for item in cmds:
                    c = str(
                        (item.get("command") or item.get("code") or item.get("cmd") or "")
                        if isinstance(item, dict)
                        else item
                    )
                    if c and not _INTERACTIVE_FLAG_RE.search(c):
                        destructive_decision = _check_destructive_command(cfg, c)
                        if destructive_decision is not None:
                            return destructive_decision
                        shell_read_decision = _check_shell_read_bypass(cfg, c)
                        if shell_read_decision is not None:
                            return shell_read_decision
        return {"decision": "allow"}

    if is_mcp and tool_name == "fb_apply_edits":
        if not args.get("dry_run"):
            lock_decision = _check_collab_write_lock(_resolve_gate_sid(payload, sid, tool_name))
            if lock_decision is not None:
                return lock_decision
            edited_paths: list[str] = []
            for ed in (args.get("edits") or []):
                if isinstance(ed, dict) and ed.get("path"):
                    ep = str(ed["path"])
                    edited_paths.append(ep)
                    _invalidate_session_reads(cfg, sid, ep)
            _record_session_edit_guard(cfg, sid, file_paths=edited_paths)
        return {"decision": "allow"}

    if is_mcp and tool_name in _MCP_DISCOVERY_DEDUP_ONLY:
        guard_decision = _check_discovery_guard(
            cfg,
            sid=sid,
            tool_name=tool_name,
            args=args,
            step_idx=step_idx,
            count_streak=False,
        )
        if guard_decision is not None:
            return guard_decision
        return {"decision": "allow"}

    if not is_mcp and tool_name == "run_command":
        _reset_discovery_streak(cfg, sid)
        cmd = str(args.get("CommandLine", ""))
        if sid and cmd and _looks_like_test_evidence_command(cmd):
            try:
                from . import collab_blackboard

                collab_blackboard.record_test_evidence(sid, command=cmd[:180], summary="invoked (exit status unverified)")
            except Exception:
                pass
        cwd_arg = str(args.get("Cwd") or args.get("cwd") or "").strip()
        destructive_decision = _check_destructive_command(cfg, cmd)
        if destructive_decision is not None:
            return destructive_decision
        commit_lock = _check_git_commit_consensus_lock(sid, cmd)
        if commit_lock is not None:
            return commit_lock
        if cmd.strip() and not args.get("RunPersistent") and not _INTERACTIVE_FLAG_RE.search(cmd):
            shell_read_decision = _check_shell_read_bypass(cfg, cmd, cwd=cwd_arg)
            if shell_read_decision is not None:
                return shell_read_decision
        if should_skip_command(cmd, args):
            return {"decision": "allow"}
        if cfg.guard_tool_loops and sid:
            guard_state = _load_session_guard(_session_guard_cache_path(cfg, sid))
            compact_ts = _get_compaction_epoch_ts(cfg)
            fail_count = _count_consecutive_cmd_failures(
                cfg,
                sid=sid,
                cmd=cmd,
                ledger_offset=int(guard_state.get("ledger_offset", 0) or 0),
                compact_ts=compact_ts,
                ttl_seconds=cfg.guard_session_ttl_seconds,
            )
            if fail_count >= cfg.guard_repeat_failures:
                return {
                    "decision": "deny",
                    "reason": (
                        f"Blocked repeat failing command (failed {fail_count}x consecutively in this session "
                        "with no file edits since). Stop retrying the identical command; inspect the error, "
                        "edit the target file, or report the blocker."
                    ),
                }
            prev_step = guard_state.get("prev_tool_step")
            replayed_step = (
                step_idx is not None
                and isinstance(prev_step, int)
                and step_idx <= prev_step
            )
            if (
                not replayed_step
                and guard_state.get("prev_tool_sig")
                and guard_state.get("prev_tool_sig") == guard_state.get("last_tool_sig")
                and float(guard_state.get("prev_tool_sig_epoch", 0.0) or 0.0) >= compact_ts
            ):
                return {
                    "decision": "deny",
                    "reason": (
                        "Blocked consecutive identical tool call (`run_command` with identical arguments). "
                        "Do not repeat the exact same call back-to-back; reuse prior output, change arguments, or pivot."
                    ),
                }
        prefix = resolve_runner_prefix(runner_prefix)
        b64 = encode_command_b64(cmd)
        if _is_bounded_shell_file_slice(cmd, cfg.guard_read_max_lines):
            return {
                "decision": "allow",
                "overwrite": {
                    "CommandLine": f"{prefix} bypass --b64 {b64}",
                },
            }
        sid_flag = f" --sid {sid}" if sid else ""
        return {
            "decision": "allow",
            "overwrite": {
                "CommandLine": f"{prefix} exec{sid_flag} --b64 {b64}",
            },
        }

    if tool_name in _DISCOVERY_TOOL_NAMES:
        guard_decision = _check_discovery_guard(
            cfg,
            sid=sid,
            tool_name=tool_name,
            args=args,
            step_idx=step_idx,
        )
        if guard_decision is not None:
            return guard_decision
        return {"decision": "allow"}

    if tool_name in _READ_TOOL_NAMES:
        abs_path = str(args.get("AbsolutePath") or args.get("Path") or args.get("path") or "").strip()
        if cfg.guard_reads:
            bounded = False
            slice_start: int | None = None
            slice_end: int | None = None
            start_line = args.get("StartLine") if args.get("StartLine") is not None else args.get("start_line")
            end_line = args.get("EndLine") if args.get("EndLine") is not None else args.get("end_line")
            if isinstance(start_line, int) and not isinstance(start_line, bool) and isinstance(end_line, int) and not isinstance(end_line, bool):
                if end_line - start_line + 1 <= cfg.guard_read_max_lines:
                    bounded = True
                    if start_line >= 1 and end_line >= start_line:
                        slice_start = start_line
                        slice_end = end_line
            if not bounded and tool_name == "sqz_read_file":
                limit = args.get("limit")
                if isinstance(limit, int) and not isinstance(limit, bool) and 0 < limit <= cfg.guard_read_max_lines:
                    bounded = True
                    offset = args.get("offset", 1)
                    if isinstance(offset, int) and not isinstance(offset, bool) and offset >= 1:
                        slice_start = offset
                        slice_end = offset + limit - 1
            if abs_path:
                file_path = Path(abs_path)
                suffix = file_path.suffix.lower()
                if suffix in _NON_TEXT_SUFFIXES:
                    return {"decision": "allow"}
                hint = _build_read_guard_hint(cfg, abs_path, suffix)
                if not bounded:
                    line_count = _count_file_lines_up_to(file_path, cfg.guard_read_max_lines)
                    byte_size = _file_byte_size(file_path)
                    exceeds_lines = line_count is not None and line_count > cfg.guard_read_max_lines
                    exceeds_bytes = byte_size is not None and byte_size > cfg.guard_read_max_bytes
                    if exceeds_lines or exceeds_bytes:
                        if (
                            _effective_auto_slice_read(cfg)
                            and exceeds_lines
                            and not is_mcp
                            and tool_name in {"read_file", "view_file"}
                            and suffix not in _DATA_LOG_SUFFIXES
                        ):
                            slice_end_target = cfg.guard_read_max_lines
                            slice_cap = cfg.guard_read_max_bytes * 2
                            slice_bytes = _slice_byte_size_up_to(file_path, 1, slice_end_target, slice_cap)
                            if slice_bytes is not None and slice_bytes <= slice_cap:
                                overwrite_args: dict[str, Any] = (
                                    {"offset": 1, "limit": slice_end_target}
                                    if tool_name == "sqz_read_file"
                                    else {"StartLine": 1, "EndLine": slice_end_target}
                                )
                                eff_args = {**args, **overwrite_args}
                                dedup_decision = _check_and_record_session_read(
                                    cfg,
                                    sid=sid,
                                    tool_name=tool_name,
                                    abs_path=abs_path,
                                    args=eff_args,
                                    step_idx=step_idx,
                                )
                                if dedup_decision is not None:
                                    return dedup_decision
                                _reset_discovery_streak(cfg, sid)
                                return {
                                    "decision": "allow",
                                    "overwrite": overwrite_args,
                                }
                        reason_prefix = (
                            f"File exceeds {cfg.guard_read_max_lines} lines."
                            if exceeds_lines
                            else f"File exceeds {cfg.guard_read_max_bytes} bytes ({byte_size} bytes)."
                        )
                        return {
                            "decision": "deny",
                            "reason": f"{reason_prefix} {hint}",
                        }
                elif slice_start is not None and slice_end is not None:
                    bounded_byte_cap = cfg.guard_read_max_bytes * 2
                    byte_size = _file_byte_size(file_path)
                    if byte_size is not None and byte_size > bounded_byte_cap:
                        slice_bytes = _slice_byte_size_up_to(file_path, slice_start, slice_end, bounded_byte_cap)
                        if slice_bytes is not None and slice_bytes > bounded_byte_cap:
                            return {
                                "decision": "deny",
                                "reason": f"Requested line range exceeds {bounded_byte_cap} bytes. {hint}",
                            }
        dedup_decision = _check_and_record_session_read(
            cfg,
            sid=sid,
            tool_name=tool_name,
            abs_path=abs_path,
            args=args,
            step_idx=step_idx,
        )
        if dedup_decision is not None:
            return dedup_decision
        _reset_discovery_streak(cfg, sid)
        return {"decision": "allow"}

    if tool_name in _WRITE_TOOL_NAMES:
        # u18 leak root cause: native write payloads may omit the conversation
        # id, leaving sid empty -> the gate used to skip entirely.
        eff_sid = _resolve_gate_sid(payload, sid, tool_name)
        lock_decision = _check_collab_write_lock(eff_sid)
        if lock_decision is not None:
            return lock_decision
        target_path = str(
            args.get("Path") or args.get("AbsolutePath") or args.get("TargetFile") or args.get("path") or ""
        ).strip()
        if tool_name == "write_file" and cfg.guard_writes:
            if args.get("Overwrite") and not args.get("Append") and not args.get("ArtifactMetadata"):
                if target_path:
                    p = Path(target_path)
                    if p.is_file():
                        line_count = _count_file_lines_up_to(p, cfg.guard_write_max_lines)
                        if line_count is not None and line_count > cfg.guard_write_max_lines:
                            return {
                                "decision": "deny",
                                "reason": (
                                    f"Existing file exceeds {cfg.guard_write_max_lines} lines. "
                                    "Use `edit_file` for targeted changes instead of full-file `write_file` overwrite "
                                    "(saves output & replay tokens)."
                                ),
                            }
        if cfg.guard_read_dedup and sid and target_path:
            _invalidate_session_reads(cfg, sid, target_path)
        _record_session_edit_guard(cfg, sid, file_paths=[target_path] if target_path else None)
        return {"decision": "allow"}

    if tool_name in _URL_TOOL_NAMES and cfg.guard_urls:
        url = str(args.get("Url") or args.get("url") or "").strip()
        gh_match = _GITHUB_REPO_URL_RE.match(url)
        if gh_match:
            slug = gh_match.group(1)
            return {
                "decision": "deny",
                "reason": (
                    f"Direct {tool_name} blocked for GitHub repo `{url}`. "
                    f"Run `git clone --depth 1 https://github.com/{slug}.git` into a temp/scratch dir "
                    "and inspect via `codebase-memory-mcp` (`index_repository`/`get_architecture`/`search_graph`) "
                    "or `frostbyte map` / `frostbyte read --outline` instead."
                ),
            }
        return {
            "decision": "deny",
            "reason": (
                f"Direct {tool_name} blocked by frostbyte guard for `{url}`. "
                f"Fetch clean markdown via `https://r.jina.ai/{url}` (or condense via `run_command`) "
                "and query via `ctx_index` + `ctx_search` instead of dumping raw HTML."
            ),
        }

    return {"decision": "allow"}


def _resolve_session_workspace(payload: dict[str, Any] | None) -> Path | None:
    """Resolve workspace directory from Antigravity SessionStart stdin payload."""
    if isinstance(payload, dict):
        candidates: list[str] = []
        for key in ("workspacePaths", "workspace_paths", "workspaceRoots", "workspace_roots"):
            vals = payload.get(key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str) and item.strip():
                        candidates.append(item.strip())
        cwd_val = payload.get("cwd")
        if isinstance(cwd_val, str) and cwd_val.strip():
            candidates.append(cwd_val.strip())
        for raw in candidates:
            p = Path(raw)
            if p.is_dir():
                return p.resolve()
    cwd = Path.cwd()
    return cwd if cwd.is_dir() else None


def _build_session_tool_reminder(cfg: Config) -> str:
    """Return a compact tool-policy reminder for SessionStart context injection."""
    discover = (
        "codebase-memory-mcp (search_graph/get_file_outline/get_code_snippet/trace_path) -> frostbyte map/refs"
        if cfg.prefer_codebase_memory
        else "frostbyte map/refs"
    )
    return (
        f"[FrostByte Tool Policy] Discover: {discover}. "
        "Read: frostbyte read <path> (--outline|--symbol|--start --end) or bounded read_file. "
        "Write: edit_file or frostbyte edit (avoid full-file write_file overwrite). "
        "Pull-only advisories: frostbyte advisory --sid <sid> (mid-task helper notes; never pushed)."
    )


def handle_session_start(
    payload: dict[str, Any] | None = None,
    *,
    config: Config | None = None,
) -> dict[str, Any]:
    """Build Antigravity SessionStart injectSteps JSON payload (fail-open -> {})."""
    try:
        from .batch_tools import session_snapshot
        from .output_budget import SNAPSHOT_BYTE_CAP, truncate_head_tail_utf8

        cfg = config or Config.from_env()
        workspace = _resolve_session_workspace(payload)
        if workspace is None:
            return {}
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                from . import web_relay_store

                rdir_ss = (Path(cfg.data_dir).expanduser().resolve() / "web_relay").resolve()
                ws_rid_ss = web_relay_store.build_workspace_relay_id(workspace)
                if ws_rid_ss.startswith("ws_"):
                    web_relay_store.update_state(
                        {"active_workspace_relay_id": ws_rid_ss, "active_workspace_cwd": str(workspace)},
                        base_dir=rdir_ss,
                    )
            except Exception:
                pass
        reminder = _build_session_tool_reminder(cfg)
        reminder_bytes = len(reminder.encode("utf-8")) + 1
        snapshot = session_snapshot(
            str(workspace),
            max_bytes=max(256, SNAPSHOT_BYTE_CAP - reminder_bytes),
        )
        if not snapshot or not snapshot.strip():
            return {}
        combined, _ = truncate_head_tail_utf8(
            f"{snapshot}\n{reminder}",
            max_bytes=SNAPSHOT_BYTE_CAP,
        )
        if _is_codex_hook_payload(payload or {}):
            return {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": combined,
                }
            }
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": combined,
                    }
                }
            ]
        }
    except Exception:
        return {}


def _extract_conversation_id(payload: dict[str, Any] | None) -> str:
    data = payload if isinstance(payload, dict) else {}
    return (
        str(
            data.get("conversationId")
            or data.get("trajectoryId")
            or data.get("cascadeId")
            or data.get("sessionId")
            or data.get("session_id")
            or "default"
        ).strip()
        or "default"
    )


_WEB_RELAY_TOOL_PATH_RE = re.compile(
    r"(?:https?://|[A-Za-z]:\\|/(?:src|tests|app|home|users|var|etc|tmp)/|\./[\w.-]+"
    r"|\b[\w.-]+\.(?:py|pyw|c|cc|cpp|cxx|h|hpp|ino|js|jsx|ts|tsx|mjs|cjs|html|css|scss|json|jsonl|yaml|yml|toml|md|txt|log|bin|elf|hex|csv|sql|sh|ps1|bat|cmd)\b"
    r"|`[^`]*(?:[/\\._():]|--)[^`]*`)",
    re.IGNORECASE,
)
_WEB_RELAY_TOOL_ACTION_RE = re.compile(
    r"\b(?:edit|ubah|ganti|modifikasi|perbaiki|fix|patch|hapus|delete|remove|rename|pindahkan|"
    r"buatkan?\s+file|tulis\s+file|baca|read|cek\s+file|lihat\s+file|inspect|cari\s+di|grep|search|"
    r"audit|refactor|implement|implementasi|kerjakan|tambahkan\s+ke|pasang|tutup\s+temuan|"
    r"run|jalankan|execute|test|pytest|unittest|build|compile|flash|upload|monitor|serial|com\d+|"
    r"esp32|stm32|mcu|board|firmware|hardware|git|commit|push|pull|diff|merge|rebase|branch|stash|"
    r"restart|server|proxy|mitm|dashboard|doctor|install|uninstall|pip|npm|npx|pnpm|yarn|cmake|"
    r"idf\.py|cargo|localhost|127\.0\.0\.1|"
    r"frostbyte|web[\s_-]?relay|subagent|hook|hooks\.json|memory\.md|agents\.md|shaping_config|mcp|cdp|cookie|login)\b",
    re.IGNORECASE,
)
_WEB_RELAY_SHORT_CONT_RE = re.compile(
    r"^(?:lanjut|lanjutkan|continue|coba|cek|cek\s+lagi|ulangi|retry|sudah|oke|ok|ya|iya|sip|gas|"
    r"tidak|bukan|itu|tadi|barusan|kenapa\s+error|masih\s+error|gagal|belum\s+jalan)[!.?]*$",
    re.IGNORECASE,
)
_WEB_RELAY_QA_RE = re.compile(
    r"\b(?:apa\s+itu|apa\s+beda(?:nya)?|perbedaan|jelaskan|ceritakan|rangkum|ringkas|terjemahkan|translate|"
    r"artinya|bagaimana\s+(?:cara|prinsip|kerja)|mengapa|kenapa\s+(?:secara|bisa)|kapan\s+sebaiknya|"
    r"mana\s+yang\s+lebih|bandingkan|compare|explain|what\s+(?:is|are)|why\s+(?:does|do|is|are)|"
    r"how\s+(?:does|do|to)|difference\s+between|summarize|summarise|brainstorm|ide|konsep|teori|rumus|hitung|konversi)\b",
    re.IGNORECASE,
)
_WEB_RELAY_QA_STARTER_RE = re.compile(
    r"^(?:apa|siapa|kapan|dimana|di\s+mana|mengapa|kenapa|bagaimana|jelaskan|explain|what|why|how|who|when|where)\b",
    re.IGNORECASE,
)
_DIRECT_MAIN_IDE_RE = re.compile(
    r"\b(?:tanya|bertanya\s+(?:ke|pada)|untuk|ke)\s+(?:model\s+)?(?:main\s+ide|ide\s+model|executor)\b"
    r"|\bmodel\s+main\s+ide\b|\bask\s+(?:the\s+)?main\s+ide(?:\s+model)?\b",
    re.IGNORECASE,
)


def classify_web_relay_intent(prompt: str) -> tuple[str, str]:
    """Classify user prompt into ('tools' | 'web_relay' | 'auto' | 'skip', reason)."""
    text = (prompt or "").strip()
    if not text:
        return "skip", "empty"
    low = text.lower()
    if any(tok in low for tok in ("[fb-web-relay]", "fb_web_chat", "fb_web_status", "fb_web_reply", "fb-web-relay")):
        return "skip", "internal_relay"
    if _DIRECT_MAIN_IDE_RE.search(text) and not _WEB_RELAY_TOOL_ACTION_RE.search(text):
        return "skip", "direct_main_ide"
    if _WEB_RELAY_TOOL_PATH_RE.search(text):
        return "tools", "path_or_code"
    if _WEB_RELAY_TOOL_ACTION_RE.search(text):
        return "tools", "tool_keyword"
    if _WEB_RELAY_SHORT_CONT_RE.match(text):
        return "tools", "short_continuation"
    words = text.split()
    if len(words) <= 3 and "?" not in text and not _WEB_RELAY_QA_STARTER_RE.match(text):
        return "tools", "terse_followup"
    if _WEB_RELAY_QA_RE.search(text):
        return "web_relay", "standalone_qa"
    return "auto", "ambiguous"


def _extract_transcript_turn_info(transcript_path_raw: Any) -> tuple[str, str, str, bool]:
    """Return ``(user_step_str, prompt_text, latest_source, has_post_user_activity)`` from transcript tail."""
    raw_path = str(transcript_path_raw or "").strip()
    if not raw_path:
        return "", "", "", False
    try:
        p = Path(raw_path).expanduser()
        if not p.is_file():
            return "", "", "", False
        fsize = p.stat().st_size
        if fsize > 262144:
            with p.open("rb") as fh:
                fh.seek(-262144, os.SEEK_END)
                raw_text = fh.read().decode("utf-8", errors="replace")
            lines = raw_text.splitlines()[1:]
        else:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        latest_source = ""
        has_post_user_activity = False
        for ln in reversed(lines[-300:]):
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            src = str(rec.get("source") or "").strip().upper()
            if src and not latest_source:
                latest_source = src
            if src == "USER_EXPLICIT" and isinstance(rec.get("content"), str):
                content = rec["content"]
                m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
                if m:
                    extracted = m.group(1).strip()
                    if extracted:
                        step_val = str(rec.get("step_index") or "").strip()
                        return step_val, extracted, latest_source, has_post_user_activity
                elif "<SYSTEM_MESSAGE>" not in content:
                    extracted = content.strip()
                    if extracted:
                        step_val = str(rec.get("step_index") or "").strip()
                        return step_val, extracted, latest_source, has_post_user_activity
            is_session_start_sys = src in ("SYSTEM", "SYSTEM_SDK") and (
                "injected by a SessionStart hook:" in str(rec.get("content") or "")
            )
            if (src in ("SYSTEM", "SYSTEM_SDK") and not is_session_start_sys) or (
                src == "MODEL" and str(rec.get("content") or "").strip()
            ):
                has_post_user_activity = True
        return "", "", latest_source, has_post_user_activity
    except OSError:
        return "", "", "", False


def _extract_latest_user_turn_meta(transcript_path_raw: Any) -> tuple[str, str]:
    """Return ``(step_index_str, prompt_text)`` for the latest USER_EXPLICIT <USER_REQUEST> entry."""
    step_val, extracted, _, _ = _extract_transcript_turn_info(transcript_path_raw)
    return step_val, extracted


def _extract_prompt_from_transcript(transcript_path_raw: Any) -> str:
    _, extracted = _extract_latest_user_turn_meta(transcript_path_raw)
    return extracted


def _extract_workspace_cwd(data: dict[str, Any]) -> Path:
    import urllib.parse

    for key in ("cwd", "workingDirectory", "working_directory", "workspacePath", "workspace_path"):
        val = str(data.get(key) or "").strip()
        if val:
            p = Path(val).expanduser()
            if p.is_dir():
                return p.resolve()
    for list_key in ("workspacePaths", "workspace_paths", "workspaceRoots", "workspace_roots"):
        vals = data.get(list_key)
        if isinstance(vals, list):
            for raw in vals:
                val = str(raw or "").strip()
                if val:
                    p = Path(val).expanduser()
                    if p.is_dir():
                        return p.resolve()
    uris = data.get("workspaceUris") or data.get("workspace_uris")
    if isinstance(uris, list):
        for raw in uris:
            s = str(raw or "").strip()
            if s.startswith("file://"):
                parsed = urllib.parse.urlparse(s)
                fs_path = urllib.parse.unquote(parsed.path)
                if os.name == "nt" and fs_path.startswith("/") and len(fs_path) > 2 and fs_path[2] == ":":
                    fs_path = fs_path[1:]
                p = Path(fs_path)
                if p.is_dir():
                    return p.resolve()
    return Path.cwd()


def _try_dashboard_collab_dispatch(
    job: dict[str, Any],
    *,
    port: int = 8787,
    timeout_sec: float = 0.65,
) -> dict[str, Any]:
    """Ask local Dashboard server to start & track a collab job; returns response dict or {}."""
    try:
        import urllib.request

        req = urllib.request.Request(
            f"http://127.0.0.1:{int(port)}/api/collab/dispatch",
            data=json.dumps(job, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=max(0.2, float(timeout_sec))) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and parsed.get("ok"):
            return parsed
    except Exception:
        pass
    return {}


def handle_pre_invocation(
    payload: dict[str, Any] | None = None,
    *,
    config: Config | None = None,
    relay_base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build Antigravity PreInvocation injectSteps JSON for smart 3-tier routing & Blackboard advisories (fail-open -> {})."""
    try:
        from . import collab_blackboard, smart_router, web_relay_store

        data = payload if isinstance(payload, dict) else {}
        raw_key = str(
            data.get("conversationId")
            or data.get("trajectoryId")
            or data.get("cascadeId")
            or data.get("sessionId")
            or data.get("session_id")
            or data.get("relayId")
            or data.get("relay_id")
            or data.get("sessionKey")
            or data.get("session_key")
            or ""
        ).strip()

        env_relay_dir = (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip()
        if relay_base_dir is not None:
            rdir = Path(relay_base_dir).expanduser().resolve()
        elif env_relay_dir:
            rdir = Path(env_relay_dir).expanduser().resolve()
        elif config is not None:
            rdir = (Path(config.data_dir).expanduser().resolve() / "web_relay").resolve()
        else:
            rdir = web_relay_store.resolve_web_relay_dir()

        env_collab_dir = (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip()
        if env_collab_dir:
            cdir: Path | None = Path(env_collab_dir).expanduser().resolve()
        elif config is not None:
            cdir = (Path(config.data_dir).expanduser().resolve() / "collab").resolve()
        elif relay_base_dir is not None:
            cdir = (Path(relay_base_dir).expanduser().resolve().parent / "collab").resolve()
        else:
            cdir = None

        env_mitm_dir = (os.environ.get("FROSTBYTE_MITM_DIR") or "").strip()
        if env_mitm_dir:
            mdir: Path | None = Path(env_mitm_dir).expanduser().resolve()
        elif config is not None:
            mdir = (Path(config.data_dir).expanduser().resolve() / "mitm").resolve()
        elif relay_base_dir is not None:
            mdir = (Path(relay_base_dir).expanduser().resolve().parent / "mitm").resolve()
        else:
            mdir = Config.from_env().data_dir / "mitm"

        rid = web_relay_store.validate_relay_id(raw_key) if raw_key else "default"
        relay_file = (rdir / "relays" / f"{rid}.json") if raw_key else None
        relay_state = (
            web_relay_store.load_relay(rid, base_dir=rdir)
            if (relay_file is not None and relay_file.is_file())
            else {}
        )
        is_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        allow_bg = (not is_pytest) and (relay_base_dir is None)

        # Heartbeat: stamp the agent's board with the last real turn time so the CIE wake
        # supervisor only launches a headless build worker when the agent is genuinely idle.
        if not is_pytest and rid and rid != "default" and cdir is not None:
            try:
                _hb_path, _ = collab_blackboard._board_paths(rid, cdir)
                if _hb_path.is_file():
                    collab_blackboard.update_blackboard(rid, {"last_agent_activity": time.time()}, base_dir=cdir)
            except Exception:
                pass

        t_path = data.get("transcriptPath") or data.get("transcript_path")
        if not t_path and allow_bg and rid and rid != "default":
            cand_tr = Path.home() / ".gemini" / "antigravity" / "brain" / rid / ".system_generated" / "logs" / "transcript.jsonl"
            if cand_tr.is_file():
                t_path = str(cand_tr)
        user_step, transcript_prompt, latest_source, has_post_user_activity = _extract_transcript_turn_info(t_path)
        prompt = str(
            data.get("lastUserInput")
            or data.get("userInput")
            or data.get("prompt")
            or ""
        ).strip()
        if not prompt:
            prompt = transcript_prompt

        if rid and rid != "default" and not has_post_user_activity:
            try:
                cfg_guard = config if config is not None else Config.from_env()
                if cfg_guard.guard_tool_loops:
                    gpath = _session_guard_cache_path(cfg_guard, rid)
                    if gpath.is_file():
                        gstate = _load_session_guard(gpath)
                        if int(gstate.get("no_diff_tool_turns", 0) or 0) != 0:
                            gstate["no_diff_tool_turns"] = 0
                            _save_session_guard(gpath, gstate)
            except Exception:
                pass

        def _log_route(
            route_val: str,
            reason_val: str,
            model_val: str,
            injected_val: bool,
            inv_idx: int = 0,
            *,
            router_source: str = "",
            router_model: str = "",
            helper_error: str = "",
            web_model: str = "",
            task_id: str = "",
            outcome: str = "",
            router_ms: int | None = None,
            relay_target: str = "",
        ) -> None:
            try:
                web_relay_store.append_auto_route_log(
                    {
                        "conversation_id": rid,
                        "invocation_num": inv_idx,
                        "route": route_val,
                        "reason": reason_val,
                        "model": model_val,
                        "injected": injected_val,
                        "prompt_preview": prompt,
                        "router_source": router_source,
                        "router_model": router_model,
                        "helper_error": helper_error,
                        "web_model": web_model,
                        "task_id": task_id,
                        "outcome": outcome,
                        "router_ms": router_ms,
                        "relay_id": relay_target,
                    },
                    base_dir=rdir,
                )
            except Exception:
                pass

        if relay_state.get("relay_enabled") is True:
            sub_id = str(relay_state.get("subagent_id") or "").strip() or "none"
            model_val = str(relay_state.get("model") or "auto").strip() or "auto"
            msg = (
                f"[FrostByte Web Relay ACTIVE | session_key={rid} | subagent_id={sub_id}] "
                "Delegate to flash_lite subagent `fb-web-relay`; "
                "never poll fb_web_status from main context."
            )
            if prompt:
                _log_route("forced_relay", "relay_enabled", model_val, True, 0)
            return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}

        if relay_state.get("relay_enabled") is False:
            return {}

        agent_name = str(data.get("agentName") or data.get("agent_name") or "").strip().lower()
        parent_cid = str(data.get("parentConversationId") or data.get("parent_conversation_id") or "").strip()
        if agent_name == "fb-web-relay" or parent_cid:
            return {}

        state = web_relay_store.load_state(base_dir=rdir)
        from . import web_relay_client as _wrc
        _relay_ready = _wrc.relay_ready_for_dispatch(state, rdir)
        policy = smart_router.normalize_route_policy(
            state.get("auto_route_policy"),
            auto_route_enabled=state.get("auto_route"),
        )

        inv_raw = data.get("invocationNum")
        inv_num = 0
        if inv_raw is not None:
            try:
                inv_num = int(inv_raw)
            except (TypeError, ValueError):
                inv_num = 0

        prev_board = collab_blackboard.load_blackboard(rid, base_dir=cdir)
        goal_norm = " ".join(prompt.split())[:280]
        prev_goal_norm = str(prev_board.get("goal_summary") or "")
        has_prior_turn = bool(prev_goal_norm or str(prev_board.get("last_user_step") or "").strip())
        is_resumed_step = bool(
            inv_num == 0
            and has_prior_turn
            and (
                (user_step and str(prev_board.get("last_user_step") or "") == user_step)
                or has_post_user_activity
                or (latest_source in ("SYSTEM", "SYSTEM_SDK", "MODEL") and prev_goal_norm and goal_norm == prev_goal_norm)
            )
        )

        # Non-blocking (<25ms) Shared Blackboard advisory / escalation path for follow-up or resumed subagent steps
        if inv_num != 0 or is_resumed_step:
            board = prev_board
            if board.get("escalation_flag"):
                reason = str(board.get("last_escalation_reason") or "web_relay_incomplete")
                collab_blackboard.update_blackboard(rid, {"escalation_flag": False, "last_escalation_reason": ""}, base_dir=cdir)
                esc_msg = (
                    f"[FrostByte Auto-Escalation | reason={reason} | fb_sid={rid}] "
                    "Web Relay could not complete with local context. Proceed directly with local workspace tools."
                )
                return {"injectSteps": [{"systemMessage": {"systemMessage": esc_msg}}]}
            # CIE build tree ready -> surface it at the START of the turn (before any tool-call)
            # so the queued idea tree gets implemented immediately rather than after the turn.
            # Not spawn-gated (it only drains the board + injects a message, like an advisory).
            if board.get("cie_build_pending"):
                _cie_note = collab_blackboard.next_cie_build_note(rid, base_dir=cdir)
                if _cie_note:
                    return {"injectSteps": [{"systemMessage": {"systemMessage": _cie_note}}]}
            note = collab_blackboard.pop_next_advisory_note(rid, base_dir=cdir)
            if note:
                adv_msg = (
                    f"[FrostByte Smart Collab Advisory | purpose={note.get('purpose') or 'consult'} "
                    f"| source={note.get('source') or 'web_relay'} | model={note.get('model') or 'auto'} | fb_sid={rid}]\n"
                    f"{note.get('text') or ''}"
                )
                return {"injectSteps": [{"systemMessage": {"systemMessage": adv_msg}}]}
            # Mid-loop Stage-2 trigger: if Main IDE Model edited code mid-turn, start post_fix_review
            # in background while verification/tests continue so review arrives before final summary.
            if (
                allow_bg
                and _relay_ready
                and policy in ("smart", "aggressive")
                and (str(board.get("last_route") or "") == "tools" or bool(board.get("requires_post_review")))
                and bool(board.get("requires_post_review"))
            ):
                ws_raw = str(board.get("workspace_cwd") or "").strip()
                ws_path = Path(ws_raw) if ws_raw else None
                pending_rev = board.get("pending_web_task") if isinstance(board.get("pending_web_task"), dict) else {}
                rev_already_running = (
                    str(pending_rev.get("status") or "") == "running"
                    and str(pending_rev.get("purpose") or "") == "post_fix_review"
                )
                if (
                    ws_path
                    and ws_path.is_dir()
                    and not rev_already_running
                    and int(board.get("review_round") or 0) < 2
                    and (time.time() - float(board.get("last_review_at") or 0.0)) >= 90.0
                ):
                    cur_diff_hash = smart_router.compute_git_diff_hash(ws_path)
                    if (
                        cur_diff_hash
                        and cur_diff_hash != str(board.get("baseline_diff_hash") or "")
                        and cur_diff_hash != str(board.get("last_review_diff_hash") or "")
                        and cur_diff_hash != str(board.get("approved_diff_hash") or "")
                    ):
                        prio_files = [str(p) for p in (board.get("modified_files") or []) if str(p).strip()]
                        diff_block, diff_files = smart_router.pack_git_diff_context(
                            cwd=ws_path,
                            max_bytes=5120,
                            priority_files=prio_files,
                        )
                        if diff_block and collab_blackboard.try_claim_post_fix_review(
                            rid,
                            diff_hash=cur_diff_hash,
                            cooldown_sec=90.0,
                            files_changed=diff_files,
                            base_dir=cdir,
                        ):
                            test_info = board.get("last_test_summary") if isinstance(board.get("last_test_summary"), dict) else {}
                            test_cmd = str(test_info.get("command") or "")
                            test_status = str(test_info.get("summary") or "").strip()
                            test_ec = test_info.get("exit_code")
                            if test_ec is not None:
                                test_ev = f"{test_cmd} ({test_status})" if (test_cmd and test_status) else f"exit_code={test_ec} ({test_cmd})"
                                try:
                                    test_ver = int(test_ec) == 0
                                except (TypeError, ValueError):
                                    test_ver = False
                            else:
                                test_ev = f"{test_cmd} ({test_status})" if (test_cmd and test_status) else test_cmd
                                test_ver = bool(test_info.get("verified"))
                            rev_prompt = smart_router.build_post_fix_review_prompt(
                                diff_block,
                                last_user_text=str(board.get("goal_summary") or ""),
                                changed_files=diff_files,
                                test_summary=test_ev,
                                test_verified=test_ver,
                                agreed_contract=board.get("debate_agreed_contract") or [],
                            )
                            rev_model, rev_effort = smart_router.pick_smart_web_model(
                                rev_prompt,
                                preferred_model=("fast" if str(state.get("auto_route_model") or "").strip().lower() == "fast" else "smart"),
                                state=state,
                                purpose="post_fix_review",
                            )
                            rev_job = {
                                "session_key": rid,
                                "purpose": "post_fix_review",
                                "prompt": rev_prompt,
                                "model": rev_model,
                                "effort": rev_effort,
                                "relay_id": smart_router.build_collab_relay_id(
                                    rid,
                                    workspace_cwd=board.get("workspace_cwd") or _extract_workspace_cwd(data),
                                ),
                                "diff_hash": cur_diff_hash,
                                "max_hops": 5,
                                "max_hops_cap": 9,
                                "dynamic_max_hops": True,
                                "max_loop_seconds": 360 if rev_model == "pro" else 200,
                                "timeout": 240 if rev_model == "pro" else 120,
                                "wait_seconds": 0.0,
                                "collab_dir": str(cdir) if cdir else None,
                                "relay_dir": str(rdir) if rdir else None,
                                "mitm_dir": str(mdir) if mdir else None,
                                "cwd": str(ws_path),
                            }
                            if not _try_dashboard_collab_dispatch(rev_job, timeout_sec=0.35).get("task_id"):
                                smart_router.trigger_collab_job_async(rev_job, allow_subprocess=True)
            return {}

        if not state.get("auto_route") or policy == "off":
            return {}

        # Reset per-turn diff circuit breaker on brand-new user prompts (never inherit stale counts across turns)
        if rid and rid != "default":
            try:
                cfg_guard = config if config is not None else Config.from_env()
                if cfg_guard.guard_tool_loops:
                    gpath = _session_guard_cache_path(cfg_guard, rid)
                    gstate = _load_session_guard(gpath)
                    if int(gstate.get("no_diff_tool_turns") or 0) != 0:
                        gstate["no_diff_tool_turns"] = 0
                        _save_session_guard(gpath, gstate)
            except Exception:
                pass

        model_pref = str(state.get("auto_route_model") or "auto").strip() or "auto"
        if not prompt:
            return {}
        if not _relay_ready:
            _log_route("skip", "not_logged_in", model_pref, False, inv_num)
            return {}

        prev_goal = str(prev_board.get("goal_summary") or "")
        prev_route = str(prev_board.get("last_route") or "")

        ws_cwd = _extract_workspace_cwd(data)
        decision = smart_router.classify_prompt_hybrid(
            prompt,
            policy=policy,
            preferred_model=model_pref,
            mitm_dir=mdir,
            web_state=state,
            prev_goal=prev_goal,
            prev_route=prev_route,
            workspace_name=ws_cwd.name,
            workspace_cwd=ws_cwd,
            board=prev_board,
        )
        route = decision["route"]
        reason = decision["reason"]
        target_model = decision["web_model"]
        target_effort = decision["effort"]
        router_src = decision["router_source"]
        router_mdl = str(decision.get("router_model") or "")
        helper_err = str(decision.get("helper_error") or "")
        router_ms = decision["router_ms"]
        topic = decision.get("relay_topic") or ""
        target_rid = smart_router.build_collab_relay_id(rid, workspace_cwd=ws_cwd)
        try:
            goal_now = " ".join(prompt.split())[:280]
            prev_primary = str(prev_board.get("primary_goal") or "").strip()
            prev_plan = prev_board.get("last_audit_plan") if isinstance(prev_board.get("last_audit_plan"), dict) else {}
            has_active_audit_plan = False
            if prev_plan.get("text") and not prev_plan.get("consumed_by_main"):
                p_created = float(prev_plan.get("created_at") or 0.0)
                p_ttl = float(prev_plan.get("ttl_sec") or 600.0)
                if p_created > 0.0 and (time.time() - p_created) <= p_ttl:
                    has_active_audit_plan = True
            _ack_match = re.match(
                r"^(?:oke|ok|ya)(?:[,.:!\s]+(.*))?$",
                goal_now,
                re.IGNORECASE,
            )
            _ack_tail = (_ack_match.group(1) or "").strip() if _ack_match else ""
            _is_ack_followup = bool(_ack_match) and (
                len(goal_now.split()) <= 7
                or bool(
                    re.match(
                        r"^(?:terapkan|lakukan|lanjut(?:kan)?|kerjakan|perbaiki(?:\s+semua)?|eksekusi)\b",
                        _ack_tail,
                        re.IGNORECASE,
                    )
                )
            )
            is_followup_msg = (
                len(goal_now.split()) <= 7
                or _is_ack_followup
                or bool(
                    re.match(
                        r"^(?:ada\s+ide|kenapa|mengapa|bagaimana|gimana|audit\s+lagi|cek\s+lagi|terapkan|lakukan|lanjut|perbaiki\s+semua)\b",
                        goal_now,
                        re.IGNORECASE,
                    )
                )
            )
            prev_locked = bool(
                _READONLY_GOAL_CONSTRAINT_RE.search(prev_primary)
                or _READONLY_GOAL_CONSTRAINT_RE.search(prev_goal)
            )
            releases_lock = bool(
                prev_locked
                and _NEW_ACTION_DIRECTIVE_RE.search(goal_now)
                and not _READONLY_GOAL_CONSTRAINT_RE.search(goal_now)
            )
            if releases_lock:
                is_followup_msg = False
            primary_goal_now = prev_primary if (prev_primary and is_followup_msg) else goal_now
            board_patch: dict[str, Any] = {
                "goal_summary": goal_now,
                "primary_goal": primary_goal_now,
                "last_route": route,
                "workspace_cwd": str(ws_cwd),
                "workspace_relay_id": target_rid,
                "requires_post_review": (bool(decision.get("requires_post_review")) if route == "tools" else False),
                "escalation_flag": False,
                "last_escalation_reason": "",
            }
            if user_step:
                board_patch["last_user_step"] = user_step
            helper_note_board = str(decision.get("helper_note") or "").strip()
            if helper_note_board and (
                str(prev_board.get("consensus") or "none") in ("none", "error")
                or str(prev_board.get("helper_signoff") or "pending") == "pending"
            ):
                board_patch["helper_summary"] = helper_note_board[:420]
            if route == "tools":
                board_patch["baseline_diff_hash"] = smart_router.compute_git_diff_hash(ws_cwd)
            elif route in ("web_relay", "hybrid_pack"):
                board_patch["last_audit_plan"] = {}
            if re.search(r"\b(?:jangan|don'?t|do\s+not|no)\s+(?:edit|ubah|modify|write|tulis)\b", goal_now, re.IGNORECASE):
                board_patch["modified_files"] = []
                board_patch["last_exec_summary"] = {}
                board_patch["last_peer_check_diff_hash"] = ""
            prev_plan_cons = (
                collab_blackboard.compute_plan_consensus(prev_board) if isinstance(prev_board, dict) else "none"
            )
            preserve_plan_votes = bool(
                (route == "tools" and has_active_audit_plan)
                or (
                    prev_primary
                    and primary_goal_now == prev_primary
                    and is_followup_msg
                    and not (route == "tools" and not has_active_audit_plan and prev_plan_cons == "rejected")
                )
            )
            if goal_now != prev_goal:
                board_patch["consensus"] = "pending" if (route == "tools" and board_patch["requires_post_review"]) else "none"
                board_patch["approved_diff_hash"] = ""
                board_patch["review_round"] = 0
                board_patch["last_review_diff_hash"] = ""
                board_patch["signoff_note"] = ""
                board_patch["executor_verified"] = False
                board_patch["reviewer_signoff"] = "pending"
                board_patch["helper_signoff"] = "pending"
                board_patch["signoff_model"] = ""
                board_patch["signoff_task_id"] = ""
                board_patch["last_test_summary"] = {}
                board_patch["last_error_excerpt"] = ""
                board_patch["task_active"] = False
                if not preserve_plan_votes:
                    board_patch["modified_files"] = []
                    if prev_goal and not decision.get("meta_orchestrator_audit"):
                        board_patch["last_exec_summary"] = {}
                        board_patch["last_peer_check_diff_hash"] = ""
                    board_patch["plan_consensus"] = "none"
                    board_patch["helper_plan_vote"] = "pending"
                    board_patch["reviewer_plan_vote"] = "pending"
                    board_patch["executor_plan_vote"] = "pending"
                    board_patch["plan_negotiation_round"] = 0
                    board_patch["plan_hash"] = ""
                    board_patch["approved_plan_hash"] = ""
                    board_patch["plan_objection_note"] = ""
                    board_patch["plan_debate_log"] = []
                    board_patch["debate_status"] = "idle"
                    board_patch["debate_waiting_for"] = ""
                    board_patch["plan_open_objections"] = []
                    board_patch["debate_budget"] = {}
                    board_patch["debate_progress"] = ""
                    board_patch["debate_progress_history"] = []
                    board_patch["debate_actor_stance"] = {}
                    board_patch["debate_verification"] = {}
                    board_patch["debate_last_error"] = ""
                    board_patch["debate_outcome_reason"] = ""
            collab_blackboard.update_blackboard(
                rid,
                board_patch,
                base_dir=cdir,
            )
            collab_blackboard.append_recent_turn(
                rid,
                role="user",
                text=goal_now,
                route=route,
                source=router_src,
                base_dir=cdir,
            )
            if allow_bg and target_rid.startswith("ws_"):
                web_relay_store.update_state(
                    {"active_workspace_relay_id": target_rid, "active_workspace_cwd": str(ws_cwd)},
                    base_dir=rdir,
                )
        except Exception:
            pass

        if route == "skip":
            _log_route(route, reason, target_model, False, inv_num, router_source=router_src, router_model=router_mdl, helper_error=helper_err, web_model=target_model, router_ms=router_ms)
            return {}

        if route == "helper_direct":
            direct_ans = str(decision.get("helper_note") or "").strip()
            _log_route(
                route,
                reason,
                router_mdl or "gemini-3.5-flash-lite",
                bool(direct_ans),
                inv_num,
                router_source=router_src,
                router_model=router_mdl,
                helper_error=helper_err,
                web_model=target_model,
                outcome="helper_direct",
                router_ms=router_ms,
            )
            if direct_ans:
                return {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": (
                                    f"[FrostByte Helper Direct | mode=helper_direct | model={router_mdl or 'gemini-3.5-flash-lite'} | src={router_src} | fb_sid={rid}] "
                                    "Helper (`gemini-3.5-flash-lite`) answered this prompt directly based on semantic intent. "
                                    "Do NOT invoke `fb-web-relay` or local tools; present Helper's reply below clearly to the user starting with `[Helper · gemini-3.5-flash-lite]`:\n\n"
                                    f"<<<HELPER_DIRECT_ANSWER>>>\n{direct_ans}\n<<<END_HELPER_DIRECT_ANSWER>>>"
                                )
                            }
                        }
                    ]
                }
            return {}

        try:
            _debate_board = collab_blackboard.load_blackboard(rid, base_dir=cdir)
        except Exception:
            _debate_board = None
        # Reliable expansion arming at the most frequent hook point (every tools
        # call). post_invocation has early-returns that can skip its arming, so arm
        # here too; the dispatch block just below reads expansion_due from the board.
        if route == "tools" and isinstance(_debate_board, dict) and not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                _reb = collab_blackboard.maybe_arm_expansion(rid, base_dir=cdir)
                if isinstance(_reb, dict):
                    _debate_board = _reb
            except Exception:
                pass
        if (
            route == "tools"
            and isinstance(_debate_board, dict)
            and collab_blackboard.debate_needs_redispatch(_debate_board)
        ):
            # Gate held approval after unanimous votes: re-dispatch a targeted
            # verification turn now (throttled) instead of stalling until the
            # next goal/poll cycle.
            _maybe_redispatch_gate_hold(rid, cdir=cdir, board=_debate_board, ws_cwd=ws_cwd, rdir=rdir, mdir=mdir)
        if (
            route == "tools"
            and isinstance(_debate_board, dict)
            and bool(_debate_board.get("expansion_due"))
            and str(_debate_board.get("expansion_state") or "") in ("armed", "idle", "")
            and not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            # Ronde B trigger: plan was delivered AND Stage-2 LGTM'd -> ask the
            # Reviewer for adjacent value (job claims the board atomically). Skip
            # dispatch while the persistent relay is busy (agent still using it for
            # review/consult) - firing into contention caused transient RuntimeErrors;
            # leaving it armed lets a later, idle tool-call dispatch it cleanly.
            try:
                _exp_busy = web_relay_store.relay_turn_lock_busy(target_rid or rid, rdir)
            except Exception:
                _exp_busy = False
            if not _exp_busy:
                try:
                    smart_router.trigger_collab_job_async({
                        "session_key": rid,
                        "purpose": "expansion",
                        "prompt": "expansion review",
                        "relay_id": target_rid or rid,
                        "collab_dir": str(cdir) if cdir else None,
                        "relay_dir": str(rdir) if rdir else None,
                        "cwd": str(ws_cwd) if ws_cwd else None,
                    })
                except Exception:
                    pass
        if (
            route == "tools"
            and isinstance(_debate_board, dict)
            and str(_debate_board.get("debate_status") or "").strip().lower() == "waiting_main"
        ):
            packet_txt = collab_blackboard.format_execution_brief(_debate_board)
            import hashlib as _hl

            _pkt_h = _hl.sha1(packet_txt.encode("utf-8", errors="replace")).hexdigest()[:12]
            try:
                _mk = (Path(cdir) if cdir else collab_blackboard.resolve_collab_dir(None)) / f"brief_shown_{rid}.hash"
                _shown = _mk.exists() and _mk.read_text(encoding="utf-8").strip() == _pkt_h
            except OSError:
                _shown = False
            if _shown:
                packet_txt = "(Execution brief unchanged since the last [FrostByte Execution Brief] message - refer to it.)"
            else:
                try:
                    _mk.parent.mkdir(parents=True, exist_ok=True)
                    _mk.write_text(_pkt_h, encoding="utf-8")
                except OSError:
                    pass
            open_ids = [
                str(o.get("id") or "")
                for o in (_debate_board.get("plan_open_objections") or [])
                if isinstance(o, dict)
                and str(o.get("severity") or "") in ("blocker", "major")
                and str(o.get("status") or "open") not in collab_blackboard.DEBATE_CLOSED_OBJECTION_STATUSES
            ]
            resp_flags = " ".join(f"--response-to {oid}" for oid in open_ids if oid)
            _cc_names = [str(c.get("name") if isinstance(c, dict) else c).strip() for c in (_debate_board.get("debate_agreed_contract") or [])]
            cc_flags = " ".join(f"--contract-confirmed {n}" for n in _cc_names[:10] if n)
            _has_plan = bool(collab_blackboard.executor_plan_entry(_debate_board))
            _propose_line = (
                ""
                if _has_plan
                else (
                    f"- AUTHOR the plan first (no plan of record yet): `python -m frostbyte.cli plan-vote --sid {rid} --vote agree --stance propose "
                    "--reason \"<concrete change: files, symbols, mechanism>\" --reasoning \"<why, cite file:line you verified>\" "
                    "--verify \"<exact command that proves it>\" --confidence 0.9` - you own the plan; "
                    "challengers may only object inside a bounded window.\n"
                )
            )
            msg = (
                f"[FrostByte Execution Brief | Main IDE Turn | fb_sid={rid}]\n"
                "You are the Main IDE actor: AUTHOR of the plan and executor. The full debate "
                "log is available via `python -m frostbyte.cli plan-debate-log --sid " + rid + "` (pull it only if this brief is not enough).\n"
                "Verify claims against the local repo/tests before answering. Do NOT edit files until the gate approves. "
                "Stay autonomous: do NOT ask the user to reply/continue - verify read-only and cast your plan-vote now; edits unlock automatically.\n"
                f"{packet_txt}\n"
                "Respond with your stance via CLI:\n"
                + _propose_line
                + f"- accept: `python -m frostbyte.cli plan-vote --sid {rid} --vote agree --stance accept --reasoning \"...\" --confidence 0.9 {resp_flags} {cc_flags}` "
                "(--reasoning must be your own non-empty analysis of the plan; --confidence is your calibrated certainty and must be >=0.85 "
                "after verifying claims against the repo - the quality gate keeps the debate running while any actor is below threshold; "
                "accept also requires --response-to for every open blocker/major objection and --contract-confirmed for EVERY contract name "
                "listed in the brief; a bare agree is rejected as incomplete and the gate stays locked)\n"
                f"- counter/reject: `python -m frostbyte.cli plan-vote --sid {rid} --vote object --stance counter --reason \"...\"` "
                "(cite file:line or test results)\n"
                "- lingering blocker: if the Reviewer keeps answering 'partially_resolved' on a blocker that needs local verification, "
                "do NOT loop revision rounds - verify it yourself and respond with --response-to, or explicitly accept the risk via "
                "`python -m frostbyte.cli plan-vote --sid " + rid + " --vote agree --json '{...DebateTurn...}'` with "
                "responses[].disposition='accepted_risk' and a rationale (accepted_risk closes the objection; a bare agree does not).\n"
                "- silence never blocks you: a challenger holds the gate only inside its dissent window; after that your plan stands "
                "with the dissent recorded.\n"
            )
            _log_route(
                route,
                reason,
                target_model,
                True,
                inv_num,
                router_source=router_src,
                router_model=router_mdl,
                helper_error=helper_err,
                web_model=target_model,
                outcome="debate_waiting_main",
                router_ms=router_ms,
                relay_target=target_rid,
            )
            return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}

        if route == "tools":
            det_res = (
                smart_router.try_run_deterministic_check(prompt, cwd=ws_cwd)
                if policy in ("smart", "aggressive") and not os.environ.get("PYTEST_CURRENT_TEST")
                else None
            )
            if det_res and det_res.get("output"):
                det_lbl = str(det_res.get("label") or "local_check")
                det_out = str(det_res.get("output") or "")
                _log_route(
                    "direct_runner",
                    f"deterministic:{det_lbl}",
                    "local",
                    True,
                    inv_num,
                    router_source=router_src,
                    router_model=router_mdl,
                    helper_error=helper_err,
                    web_model="local",
                    outcome="direct_runner_answered",
                    router_ms=router_ms,
                    relay_target=target_rid,
                )
                return {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": (
                                    f"[FrostByte Auto Web-Relay | mode=web_relay | model=local-runner | relay_id={target_rid} | subagent_id=none | src=direct_runner | fb_sid={rid}] "
                                    f"Deterministic check `{det_lbl}` completed locally (0 IDE API tokens). Present ONLY the output below concisely:\n\n"
                                    f"ANSWER READY (model=local-runner):\n```text\n{det_out}\n```"
                                )
                            }
                        }
                    ]
                }
            audit_plan = collab_blackboard.pop_last_audit_plan(rid, base_dir=cdir)
            if audit_plan and not smart_router._is_truncation_complaint_without_bug(str(audit_plan.get("text") or "")):
                try:
                    collab_blackboard.update_blackboard(rid, {"requires_post_review": True}, base_dir=cdir)
                except Exception:
                    pass
                _log_route(
                    route,
                    reason,
                    target_model,
                    True,
                    inv_num,
                    router_source=router_src,
                    router_model=router_mdl,
                    helper_error=helper_err,
                    web_model=target_model,
                    task_id=str(audit_plan.get("task_id") or ""),
                    outcome="tools_with_audit_plan",
                    router_ms=router_ms,
                )
                gate_board = collab_blackboard.load_blackboard(rid, base_dir=cdir)
                gate_txt = _plan_gate_instruction(
                    rid,
                    cdir=cdir,
                    plan_hash=str(audit_plan.get("plan_hash") or gate_board.get("plan_hash") or ""),
                )
                if not gate_txt:
                    gate_txt = (
                        "Pre-Execution 3-Party Gate: inactive (no recorded plan votes). Verify the plan against the local repo, "
                        "apply the exact patch via `edit_file` / `fb_apply_edits`, then run the verify command and stop concisely once passing."
                    )
                debate_log_txt = collab_blackboard.format_plan_debate_log(gate_board)
                debate_sec = f"\n\nRecent 3-Party Debate Log:\n{debate_log_txt}" if debate_log_txt else ""
                plan_msg = (
                    f"[FrostByte Mini-Team Handoff | Executor Turn | From Senior Reviewer ({audit_plan.get('model') or 'Web Relay'}) | fb_sid={rid}]\n"
                    f"{gate_txt}\n\n"
                    "Proposed plan:\n"
                    f"{str(audit_plan.get('text') or '')[:1500]}{debate_sec}"
                )
                return {"injectSteps": [{"systemMessage": {"systemMessage": plan_msg}}]}
            prespin_task_id = ""
            if decision.get("plan_prespin") and allow_bg:
                plan_prompt = smart_router.build_prespin_prompt(prompt, hints=decision.get("target_hints"), cwd=ws_cwd)
                plan_model, plan_effort = smart_router.pick_smart_web_model(
                    prompt, preferred_model="smart", state=state, purpose="plan"
                )
                prespin_job = {
                    "session_key": rid,
                    "purpose": "plan",
                    "prompt": plan_prompt,
                    "model": plan_model,
                    "effort": plan_effort,
                    "relay_id": target_rid,
                    "hints": decision.get("target_hints") or [],
                    "max_hops": 5,
                    "max_hops_cap": 9,
                    "dynamic_max_hops": True,
                    "max_loop_seconds": 360 if plan_model == "pro" else 210,
                    "timeout": 240 if plan_model == "pro" else 150,
                    "wait_seconds": 0.0,
                    "collab_dir": str(cdir) if cdir else None,
                    "relay_dir": str(rdir) if rdir else None,
                    "mitm_dir": str(mdir) if mdir else None,
                    "cwd": str(ws_cwd),
                }
                try:
                    collab_blackboard.set_pending_web_task(
                        rid,
                        task_id="prespin_pending",
                        purpose="plan",
                        model=plan_model,
                        relay_id=target_rid,
                        prompt_preview=plan_prompt,
                        hops_used=1,
                        max_hops=5,
                        status="running",
                        base_dir=cdir,
                    )
                except Exception:
                    pass
                disp_prespin = _try_dashboard_collab_dispatch(prespin_job, timeout_sec=0.35)
                prespin_task_id = str(disp_prespin.get("task_id") or "")
                dispatched_prespin = bool(prespin_task_id)
                if prespin_task_id:
                    try:
                        if disp_prespin.get("status") in ("completed", "failed", "error", "cancelled", "timed_out"):
                            collab_blackboard.clear_pending_web_task(rid, task_id=prespin_task_id, base_dir=cdir)
                        else:
                            collab_blackboard.set_pending_web_task(
                                rid,
                                task_id=prespin_task_id,
                                purpose="plan",
                                model=plan_model,
                                relay_id=target_rid,
                                prompt_preview=plan_prompt,
                                hops_used=1,
                                max_hops=5,
                                status="running",
                                base_dir=cdir,
                            )
                    except Exception:
                        pass
                if not prespin_task_id:
                    dispatched_prespin = bool(smart_router.trigger_collab_job_async(prespin_job, allow_subprocess=True))
                if dispatched_prespin:
                    try:
                        cur_b = collab_blackboard.load_blackboard(rid, base_dir=cdir)
                        if int(cur_b.get("plan_negotiation_round") or 0) == 0:
                            collab_blackboard.update_blackboard(
                                rid,
                                {
                                    "plan_negotiation_round": 1,
                                    "debate_status": str(cur_b.get("debate_status") or "idle")
                                    if str(cur_b.get("debate_status") or "idle") != "idle"
                                    else "running",
                                },
                                base_dir=cdir,
                            )
                    except Exception:
                        pass
                if not dispatched_prespin:
                    try:
                        collab_blackboard.clear_pending_web_task(rid, base_dir=cdir)
                    except Exception:
                        pass
            _log_route(
                route,
                reason,
                target_model,
                bool(allow_bg and _relay_ready and policy in ("smart", "aggressive") and (decision.get("requires_post_review") or prespin_task_id)),
                inv_num,
                router_source=router_src,
                router_model=router_mdl,
                helper_error=helper_err,
                web_model=target_model,
                task_id=prespin_task_id,
                outcome=("tools_with_prespin" if decision.get("plan_prespin") and allow_bg else ("tools_collab" if decision.get("requires_post_review") and allow_bg else "tools_kept")),
                router_ms=router_ms,
            )
            if allow_bg and _relay_ready and policy in ("smart", "aggressive") and (decision.get("requires_post_review") or prespin_task_id):
                prev_is_meta = prev_route == "web_relay" and any(
                    k in prev_goal.lower() for k in ("orchestrator", "frostbyte", "web_relay_client", "smart_router", "hook.py")
                )
                is_external_repo_ctx = prev_is_meta and not any(tok in ws_cwd.name.lower() for tok in ("super rtk", "frostbyte"))
                gather_brief = (
                    ""
                    if is_external_repo_ctx
                    else smart_router.pack_tools_gather_brief(prompt, decision=decision, cwd=ws_cwd)
                )
                parts_msg = [
                    f"[FrostByte Mini-Team | Gather -> Execute -> Verify | prespin_task={prespin_task_id or 'none'} | fb_sid={rid}]"
                ]
                helper_note_tools = str(decision.get("helper_note") or "").strip()
                if helper_note_tools:
                    parts_msg.append(
                        f"Helper (`gemini-3.5-flash-lite`) Mediator: {helper_note_tools}\n"
                        "(Sertakan ringkasan singkat berlabel `**Penengah (gemini-3.5-flash-lite):**` pada balasan Anda ke user bila relevan dengan keluhan/koordinasi tim.)"
                    )
                if gather_brief:
                    parts_msg.append(gather_brief)
                if prespin_task_id or decision.get("plan_prespin"):
                    prespin_gate_hint = _plan_gate_instruction(rid, cdir=cdir)
                    if prespin_gate_hint:
                        parts_msg.append(prespin_gate_hint)
                parts_msg.append(
                    "Collab Gate: Web Relay peer is active for this task. "
                    "Consult `fb-web-relay` (`Model=\"flash_lite\"`, `model=\"fast\"` or `\"pro\"`) if unexpected anomalies/errors occur, "
                    "or for a quick final sign-off after non-trivial code edits / live checks when no in-turn review advisory was already injected."
                )
                return {"injectSteps": [{"systemMessage": {"systemMessage": "\n\n".join(parts_msg)}}]}
            helper_note_tools = str(decision.get("helper_note") or "").strip()
            if helper_note_tools:
                return {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": (
                                    f"[FrostByte Helper Mediator | fb_sid={rid}] "
                                    f"Helper (`gemini-3.5-flash-lite`): {helper_note_tools}"
                                )
                            }
                        }
                    ]
                }
            return {}

        sub_id = str(relay_state.get("subagent_id") or "").strip() or "none"
        pre_task_id = ""
        pre_answer_text = ""
        pre_model_disp = ""
        clean_q, _ = smart_router.scrub_secrets(prompt)
        dispatch_prompt = prompt

        ctx_sections: list[str] = []
        is_meta_audit = bool(decision.get("meta_orchestrator_audit"))
        ws_relevant = smart_router.is_workspace_diff_relevant(prompt, None, cwd=ws_cwd) and not (
            is_meta_audit and not decision.get("target_hints") and not decision.get("needs_git_diff")
        )
        packed_hints = [str(h).strip() for h in (decision.get("target_hints") or []) if str(h).strip()] if ws_relevant else []
        if decision.get("needs_git_diff") and ws_relevant:
            diff_block, diff_files = smart_router.pack_git_diff_context(cwd=ws_cwd, max_bytes=6144)
            if diff_block and smart_router.is_workspace_diff_relevant(prompt, diff_files, cwd=ws_cwd):
                ctx_sections.append(diff_block)
                for df in diff_files:
                    if df not in packed_hints:
                        packed_hints.append(df)

        is_fresh_ws_chat = False
        if route in ("web_relay", "hybrid_pack") and ws_relevant:
            try:
                rel_meta = web_relay_store.load_relay(target_rid, base_dir=rdir)
                is_fresh_ws_chat = not str(rel_meta.get("conversation_id") or "").strip() or int(rel_meta.get("turn_count") or 0) == 0
            except Exception:
                is_fresh_ws_chat = False
        if ws_relevant and (
            route == "hybrid_pack"
            or decision.get("needs_local_context")
            or decision.get("needs_project_overview")
            or is_fresh_ws_chat
        ):
            has_content_ctx = False
            if route == "hybrid_pack" or decision.get("needs_project_overview") or is_fresh_ws_chat:
                tree_block, _ = smart_router.pack_workspace_tree(ws_cwd, max_entries=90)
                if tree_block:
                    ctx_sections.append(tree_block)
            if decision.get("needs_project_overview"):
                ov_block, ov_files, _ = smart_router.pack_project_overview(
                    prompt,
                    cwd=ws_cwd,
                    max_files=3,
                    max_total_bytes=7168,
                    allow_without_keyword=True,
                )
                if ov_block:
                    has_content_ctx = True
                    lbl = ", ".join(ov_files) if ov_files else "workspace tree"
                    ctx_sections.append(
                        f"Workspace project overview ({lbl}, secrets redacted):\n\n{ov_block}"
                    )
            pack_hints_filtered, already_seen_files = smart_router.filter_unseen_or_changed_hints(
                packed_hints,
                cwd=ws_cwd,
                relay_id=target_rid,
                relay_dir=rdir,
            )
            if already_seen_files:
                ctx_sections.append(
                    f"Already in current Web Relay chat history (unchanged since last sent): {', '.join(already_seen_files)}"
                )
            if mdir is not None and not is_pytest:
                ctx_block, packed_files, _, _ = smart_router.resolve_needs_context_with_helper(
                    prompt,
                    pack_hints_filtered,
                    cwd=ws_cwd,
                    mitm_dir=mdir,
                    max_files=4,
                    max_total_bytes=10240,
                )
            else:
                ctx_block, packed_files, _ = smart_router.pack_local_context(
                    prompt,
                    pack_hints_filtered,
                    cwd=ws_cwd,
                    max_files=4,
                    max_total_bytes=10240,
                )
            if ctx_block:
                has_content_ctx = True
                ctx_sections.append(
                    f"Relevant read-only local files ({', '.join(packed_files)}, secrets redacted):\n\n{ctx_block}"
                )
                if packed_files and target_rid:
                    try:
                        fps = smart_router.collect_file_fingerprints(packed_files, cwd=ws_cwd)
                        if fps:
                            web_relay_store.mark_relay_seen_files(
                                target_rid,
                                fps,
                                workspace_path=str(ws_cwd),
                                base_dir=rdir,
                            )
                    except Exception:
                        pass
            elif route == "hybrid_pack" and not has_content_ctx:
                ov_block, ov_files, _ = smart_router.pack_project_overview(
                    prompt,
                    cwd=ws_cwd,
                    max_files=3,
                    max_total_bytes=7168,
                    allow_without_keyword=True,
                )
                if ov_block:
                    lbl = ", ".join(ov_files) if ov_files else "workspace tree"
                    ctx_sections.append(
                        f"Workspace project overview ({lbl}, secrets redacted):\n\n{ov_block}"
                    )

        needs_runtime = bool(decision.get("needs_runtime_brief"))
        has_local_evidence = bool(ctx_sections)
        if route == "hybrid_pack" and not has_local_evidence and not needs_runtime:
            if not decision.get("target_hints") or is_meta_audit:
                route = "web_relay"
                needs_runtime = True
            else:
                _log_route(
                    "tools",
                    f"{reason}:no_local_evidence",
                    target_model,
                    False,
                    inv_num,
                    router_source=router_src,
                    router_model=router_mdl,
                    helper_error=helper_err,
                    web_model=target_model,
                    outcome="hybrid_no_evidence_tools",
                    router_ms=router_ms,
                    relay_target=target_rid,
                )
                return {}

        if route in ("web_relay", "hybrid_pack") and (
            needs_runtime or ctx_sections or policy in ("smart", "aggressive")
        ):
            brief = smart_router.pack_collab_brief(
                session_key=rid,
                decision=decision,
                include_logs=needs_runtime,
                relay_dir=rdir,
                mitm_dir=mdir,
                collab_dir=cdir,
                prev_goal=prev_goal,
                prev_route=prev_route,
            )
            if brief:
                ctx_sections.insert(0, brief)

        tri_role_note = ""
        if bool(decision.get("addressed_to_all_three")):
            debate_ctx = collab_blackboard.format_plan_debate_log(prev_board)
            helper_opening = " ".join(str(decision.get("helper_note") or "").split())[:1200]
            tri_role_note = (
                "\n\n[Tri-Role Roundtable - Independent Voice Separation]\n"
                "- Answer ONLY as `[2. Senior Reviewer - Web Relay]` in candid peer-engineer prose (Do NOT write `[1. Helper]` or `[3. Main IDE Executor]`).\n"
                "- Riff like peers at a whiteboard: build on Helper's `[root]` / `[branch-*]` sparks, sprout 1-2 lateral branches (`[branch-1a: ...]`) if adjacent leverage or failure modes appear, prune weak noise, and converge on what's worth building.\n"
                "- Main IDE will verify locally and may run 1-2 short cross-critique replies before final consensus."
                + (f"\n- Helper's opening take:\n  {helper_opening}" if helper_opening else "")
                + (f"\n- Prior Debate Log:\n{debate_ctx}" if debate_ctx else "")
            )

        if ctx_sections:
            proto_note = ""
            if decision["route"] == "hybrid_pack" or decision.get("needs_project_overview"):
                proto_note = (
                    "\n\n[FrostByte 3-Engineer Protocol]\n"
                    "- You already have the workspace folder, file list, and persistent workspace chat history above (do NOT re-ask unchanged files already discussed).\n"
                    "- If you need an unread file, symbol/line slice, or folder before concluding, reply ONLY with: NEEDS_CONTEXT: path/file.py:symbol_or_start-end (Helper gemini-3.5-flash will read and send it).\n"
                    "- Once you conclude edits or commands by Helper/Main IDE Model are needed, end with: NEEDS_LOCAL_TOOLS: followed by FIX_PLAN: (File [exact path + symbol/lines] | Root-Cause Idea | Concrete Change [exact Target/Replacement patch when slice is in context] | Verify [exact cmd]) so Main Model applies directly without re-reading files.\n"
                    "- If no local edits/commands are needed, give your final answer directly to the user."
                )
            dispatch_prompt = "\n\n".join(ctx_sections) + f"\n\nUser Prompt:\n{clean_q}{proto_note}{tri_role_note}"
            if route == "hybrid_pack":
                route = "web_relay"
        elif route == "hybrid_pack":
            route = "web_relay"
            dispatch_prompt = f"{clean_q}{tri_role_note}"
        elif tri_role_note:
            dispatch_prompt = f"{clean_q}{tri_role_note}"

        collab_purpose = (
            "hybrid_pack"
            if (
                decision["route"] == "hybrid_pack"
                or bool(decision.get("addressed_to_all_three"))
                or target_model in ("pro", "thinking")
            )
            else "qa"
        )
        if route == "web_relay" and allow_bg and policy in ("smart", "aggressive"):
            grace_s = 3.8 if target_model in ("fast", "flash-lite", "auto") else 0.0
            disp_res = _try_dashboard_collab_dispatch(
                {
                    "session_key": rid,
                    "purpose": collab_purpose,
                    "prompt": dispatch_prompt,
                    "model": target_model,
                    "effort": target_effort,
                    "relay_id": target_rid,
                    "hints": packed_hints,
                    "max_hops": 6 if (collab_purpose == "hybrid_pack" or target_model == "pro") else 5,
                    "max_hops_cap": 10,
                    "dynamic_max_hops": True,
                    "max_loop_seconds": 360 if target_model == "pro" else 210,
                    "timeout": 240 if target_model == "pro" else (140 if collab_purpose == "hybrid_pack" else 110),
                    "wait_seconds": grace_s,
                    "suppress_advisory": True,
                    "collab_managed": True,
                    "collab_dir": str(cdir) if cdir else None,
                    "relay_dir": str(rdir) if rdir else None,
                    "mitm_dir": str(mdir) if mdir else None,
                    "cwd": str(ws_cwd),
                },
                timeout_sec=(grace_s + 0.8 if grace_s > 0.0 else 0.65),
            )
            pre_task_id = str(disp_res.get("task_id") or "")
            if disp_res.get("status") == "completed" and disp_res.get("text"):
                pre_answer_text = str(disp_res.get("text") or "").strip()
                pre_model_disp = str(disp_res.get("model_display") or "").strip()
                try:
                    collab_blackboard.clear_pending_web_task(rid, task_id=pre_task_id, base_dir=cdir)
                    collab_blackboard.update_blackboard(
                        rid,
                        {"reviewer_summary": pre_answer_text[:420]},
                        base_dir=cdir,
                    )
                except Exception:
                    pass
            elif pre_task_id and disp_res.get("status") in ("failed", "error", "cancelled", "timed_out"):
                try:
                    collab_blackboard.clear_pending_web_task(rid, task_id=pre_task_id, base_dir=cdir)
                except Exception:
                    pass

        _log_route(
            route,
            reason,
            target_model,
            True,
            inv_num,
            router_source=router_src,
            router_model=router_mdl,
            helper_error=helper_err,
            web_model=target_model,
            task_id=pre_task_id,
            outcome=("inline_answered" if pre_answer_text else ("dispatched" if pre_task_id else "routed")),
            router_ms=router_ms,
            relay_target=target_rid,
        )

        if route == "web_relay":
            is_all_three = bool(decision.get("addressed_to_all_three"))
            helper_note = str(decision.get("helper_note") or "").strip()
            helper_block = (
                f"[1. Helper - gemini-3.5-flash-lite]\n{helper_note}"
                if helper_note
                else "[1. Helper - gemini-3.5-flash-lite]\n(Helper routed this prompt to Tri-Role Roundtable.)"
            )
            if pre_answer_text:
                m_badge = pre_model_disp or target_model
                needs_exec = ("NEEDS_LOCAL_TOOLS:" in pre_answer_text) or ("FIX_PLAN:" in pre_answer_text.upper())
                if is_all_three:
                    debate_tail = collab_blackboard.format_plan_debate_log(
                        collab_blackboard.load_blackboard(rid, base_dir=cdir)
                    )
                    debate_hint = f"\nShared Debate Log:\n{debate_tail}\n" if debate_tail else ""
                    exec_addon = ""
                    if needs_exec:
                        plan_gate_hint = _plan_gate_instruction(rid, cdir=cdir)
                        exec_addon = (
                            "\n"
                            + (f"{plan_gate_hint}\n" if plan_gate_hint else "")
                            + "- Note: Web Relay also included concrete `NEEDS_LOCAL_TOOLS` / `FIX_PLAN` steps above; verify and apply them after `[3. Main IDE Executor]` & `[4. Konsensus Diskusi 3-Engineer]`."
                        )
                    msg = (
                        f"[FrostByte Tri-Role Roundtable ANSWER READY | mode=tri_role_qa | model={m_badge} | task_id={pre_task_id} | src={router_src} | fb_sid={rid}] "
                        "This question is addressed to ALL THREE independent roles (interactive 3-engineer cross-critique enabled). Present THREE separate labeled sections plus final consensus:\n"
                        "1) Present `[1. Helper - gemini-3.5-flash-lite]` verbatim from below (do NOT rewrite or summarize Helper's own words):\n"
                        f"{helper_block}\n\n"
                        f"2) Present `[2. Senior Reviewer - Web Relay ({m_badge})]` cleanly from `<<<WEB_RELAY_ANSWER>>>` below:\n"
                        f"<<<WEB_RELAY_ANSWER>>>\n{pre_answer_text}\n<<<END_WEB_RELAY_ANSWER>>>\n\n"
                        f"{debate_hint}"
                        "3) Add `[3. Main IDE Executor]` after verifying Helper & Reviewer claims against local code/tests if needed. "
                        "Think like curious peers at a whiteboard ('Yes, and...' / `[branch-*]`): do NOT stop at Prompt A if the code reveals adjacent leverage, hidden root causes, or better UX/architecture branches — prune weak tangents and graft the strongest 1-2 branches back into `[root]`. "
                        f"If you find a factual gap, tradeoff, or a promising new branch worth riffing on, send a natural follow-up to `fb-web-relay` (`Model=\"flash_lite\"`, `relay_id=\"{target_rid}\"`, capped at 1-2 cross-critique exchanges) so Senior Reviewer can build on it before you distill the strongest branches into `[4. Konsensus Diskusi 3-Engineer]`."
                        f"{exec_addon}"
                    )
                elif needs_exec:
                    plan_gate_hint = _plan_gate_instruction(rid, cdir=cdir)
                    plan_gate_sec = f"{plan_gate_hint}\n\n" if plan_gate_hint else ""
                    exec_lead = (
                        "Respect the Pre-Execution Gate above before editing; once approved, execute"
                        if plan_gate_sec
                        else "Execute"
                    )
                    msg = (
                        f"[FrostByte Web Relay PLAN READY | mode=web_relay | model={m_badge} | task_id={pre_task_id} | src={router_src} | fb_sid={rid}] "
                        f"{plan_gate_sec}"
                        "Web Relay concluded with concrete `NEEDS_LOCAL_TOOLS` / `FIX_PLAN` directives. "
                        f"{exec_lead} the exact file/symbol/idea instructions below directly using local tools (do NOT re-scan the repo for files already specified) and verify before Stage-2 consolidation:\n\n"
                        f"<<<WEB_RELAY_ANSWER>>>\n{pre_answer_text}\n<<<END_WEB_RELAY_ANSWER>>>"
                    )
                else:
                    msg = (
                        f"[FrostByte Web Relay ANSWER READY | mode=web_relay | model={m_badge} | task_id={pre_task_id} | src={router_src} | fb_sid={rid}] "
                        + (
                            f"Helper (`gemini-3.5-flash-lite`) Mediator: {helper_note}\n"
                            "Tampilkan juga posisi penengah ini secara singkat dengan label `**Penengah (gemini-3.5-flash-lite):**` di balasan ke user.\n"
                            if helper_note
                            else ""
                        )
                        + "Web Relay has ALREADY answered this prompt during 3-tier collaboration dispatch. "
                        "Do NOT invoke `fb-web-relay` or call any local tools (unless the answer says `NEEDS_LOCAL_TOOLS:`). "
                        f"Present the answer below clearly to the user starting with `[Gemini Web Relay · {m_badge}]`:\n\n"
                        f"<<<WEB_RELAY_ANSWER>>>\n{pre_answer_text}\n<<<END_WEB_RELAY_ANSWER>>>"
                    )
            else:
                if pre_task_id and pre_task_id != "prespin_pending":
                    task_instr = (
                        f"Task already pre-dispatched (`pre_dispatched_task_id={pre_task_id}`). "
                        f"Call `fb_web_status(task_id=\"{pre_task_id}\", wait_seconds=25)` directly "
                        "(do NOT spawn a `fb-web-relay` subagent and do NOT call `fb_web_chat`); "
                        "if `status == \"running\"` (multi-hop `NEEDS_CONTEXT` may still be running), "
                        "poll `fb_web_status` up to 3 times (`wait_seconds=25`); "
                        "escalate immediately to local tools + Helper ONLY if `status` is `timed_out`/`failed`/`cancelled`, "
                        "or `status == \"completed\"` with empty `display_text`, or still `running` after 3 polls"
                    )
                else:
                    task_instr = (
                        "Delegate to subagent `fb-web-relay` (`Model=\"flash_lite\"`, prefix prompt with `[fb-web-relay]`) "
                        f"so it calls `fb_web_chat` (`relay_id=\"{target_rid}\"`, `model=\"{target_model}\"`)"
                    )
                if is_all_three:
                    msg = (
                        f"[FrostByte Tri-Role Roundtable | mode=tri_role_qa | model={target_model} | relay_id={target_rid} | subagent_id={sub_id} | src={router_src} | fb_sid={rid}] "
                        "This question is addressed to ALL THREE independent roles (interactive 3-engineer cross-critique enabled). Present THREE separate labeled sections plus final consensus:\n"
                        f"1) Present `[1. Helper - gemini-3.5-flash-lite]` verbatim:\n{helper_block}\n"
                        f"2) Gather `[2. Senior Reviewer - Web Relay ({target_model})]` via {task_instr} (instruct Web Relay to answer ONLY as `[2. Senior Reviewer - Web Relay]` as a candid peer engineer exploring divergent angles/tensions before converging — do NOT write Helper's or Main IDE's part).\n"
                        "3) Add `[3. Main IDE Executor]` after verifying Helper & Reviewer claims against local code/tests: think like a peer at a whiteboard (divergent -> convergent), follow root causes or adjacent leverage outside Prompt A if code evidence points there, prune weak branches, and run 1-2 candid cross-critique exchanges via `fb-web-relay` before distilling `[4. Konsensus Diskusi 3-Engineer]`."
                    )
                else:
                    msg = (
                        f"[FrostByte Auto Web-Relay | mode=web_relay | model={target_model} | relay_id={target_rid} | subagent_id={sub_id} | src={router_src} | fb_sid={rid}] "
                        + (
                            f"Helper (`gemini-3.5-flash-lite`) Mediator: {helper_note}\n"
                            "Tampilkan juga posisi penengah ini secara singkat dengan label `**Penengah (gemini-3.5-flash-lite):**` di balasan ke user.\n"
                            if helper_note
                            else ""
                        )
                        + f"MANDATORY ROUTING POLICY: Do NOT answer this prompt directly from your own knowledge. "
                        f"You MUST fulfill it via Gemini Web Relay: {task_instr}, then begin your final reply with `[Gemini Web Relay · {target_model}]` followed by the Gemini Web Relay response. "
                        "Auto-escalation guard: ONLY if Web Relay explicitly fails/times out or says `NEEDS_LOCAL_TOOLS:`, take over directly using local workspace tools."
                    )
        else:
            msg = (
                f"[FrostByte Auto Web-Relay | mode=decide | model={target_model} | relay_id={target_rid} | subagent_id={sub_id} | src={router_src} | fb_sid={rid}] "
                "ROUTING POLICY: Check whether this prompt strictly requires local workspace files, terminal, hardware, or repo tools. "
                "If YES, handle it directly with local tools. "
                "If NO (general Q&A, architecture advice, or reasoning without local tools), do NOT answer from your own memory - "
                f"delegate to subagent `fb-web-relay` (`Model=\"flash_lite\"`, prefix `[fb-web-relay]`) via `fb_web_chat` (`relay_id=\"{target_rid}\"`, `model=\"{target_model}\"`) and begin your final reply with `[Gemini Web Relay · {target_model}]`."
            )
        return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}
    except Exception:
        return {}


_STALL_ABORT_REASONS = frozenset(
    {"USER_CANCEL", "CANCELLED", "CANCELED", "ABORT", "ABORTED", "SAFETY", "RECITATION", "BLOCKLIST"}
)
_PREMATURE_PROMISE_RE = re.compile(
    r"^\s*(?:"
    r"(?:i(?:'ll| will)(?:\s+now)?|let me|i am going to|going to)\s+"
    r"(?:check|read|inspect|run|search|look|fix|edit|update|verify|open|list|investigate|analyze|test|check\s+out)"
    r"|(?:sekarang\s+)?saya\s+akan\s+(?:mengecek|memeriksa|membaca|menjalankan|mencari|memperbaiki|mengubah|melihat|memverifikasi|membuka)"
    r"|sebentar,?\s+(?:saya|aku)\s+(?:cek|periksa|baca|jalankan|lihat)"
    r")\b",
    re.IGNORECASE,
)


def _extract_post_invocation_text(payload: dict[str, Any]) -> str:
    for key in ("text", "output", "modelResponse", "response", "assistantMessage", "message"):
        val = payload.get(key)
        if isinstance(val, str):
            return val
        if isinstance(val, dict):
            for sub in ("text", "content", "output"):
                sv = val.get(sub)
                if isinstance(sv, str):
                    return sv
            parts = val.get("parts")
            if isinstance(parts, list):
                joined = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and not p.get("thought"))
                if joined:
                    return joined
    candidates = payload.get("candidates")
    if isinstance(candidates, list) and candidates:
        c0 = candidates[0] if isinstance(candidates[0], dict) else {}
        content = c0.get("content") if isinstance(c0.get("content"), dict) else {}
        parts = content.get("parts")
        if isinstance(parts, list):
            return "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and not p.get("thought"))
    return ""


def _count_post_invocation_tool_calls(payload: dict[str, Any]) -> int:
    for key in ("toolCalls", "toolUses", "functionCalls", "tool_calls"):
        val = payload.get(key)
        if isinstance(val, list):
            return len(val)
    resp = payload.get("response") or payload.get("modelResponse")
    if isinstance(resp, dict):
        for key in ("toolCalls", "toolUses", "functionCalls"):
            val = resp.get(key)
            if isinstance(val, list):
                return len(val)
        parts = resp.get("parts")
        if isinstance(parts, list):
            return sum(1 for p in parts if isinstance(p, dict) and "functionCall" in p)
    return 0


def _looks_like_premature_stall(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if len(stripped) > 320 or "```" in stripped:
        return False
    if _PREMATURE_PROMISE_RE.search(stripped):
        # Promise announcement ending with ellipsis/colon or a short single-sentence stub
        if stripped.endswith((":", "...", "…")) or (len(stripped) <= 160 and "\n" not in stripped):
            return True
    return False


def _post_invocation_state_path(cfg: Config) -> Path:
    return cfg.cache_dir / "post_invocation_state.json"


def _load_post_invocation_state(path: Path) -> dict[str, int]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): int(v) for k, v in raw.items() if isinstance(v, int)}
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _save_post_invocation_state(path: Path, state: dict[str, int]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Keep bounded to last 64 keys
        if len(state) > 64:
            keys = list(state.keys())[-64:]
            state = {k: state[k] for k in keys}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def handle_post_invocation(
    payload: dict[str, Any] | None = None,
    *,
    config: Config | None = None,
) -> dict[str, Any]:
    """Detect premature empty/promise-only stops and inject 1x force_continue (fail-open -> {})."""
    try:
        cfg = config or Config.from_env()
        if cfg.bypass or not cfg.anti_stall_hook or cfg.anti_stall_max_retries <= 0:
            return {}
        data = payload if isinstance(payload, dict) else {}
        conv_id = _extract_conversation_id(data)
        state_path = _post_invocation_state_path(cfg)
        state = _load_post_invocation_state(state_path)

        # Reliable expansion arming+dispatch at the EARLIEST post-invocation point,
        # before the premature-stall early-returns, so a delivered task always gets its
        # expansion cycle even if the agent stops without another tool call. Idempotent
        # per round via a state guard; the job itself claims the board atomically.
        try:
            if conv_id and conv_id != "default" and not os.environ.get("PYTEST_CURRENT_TEST"):
                from . import collab_blackboard as _cbb0

                _cdir0 = _cbb0.resolve_collab_dir()
                _bp0, _ = _cbb0._board_paths(conv_id, _cdir0)
                if _bp0.is_file():
                    _ab = _cbb0.maybe_arm_expansion(conv_id, base_dir=_cdir0)
                    if isinstance(_ab, dict) and _ab.get("expansion_due") and str(_ab.get("expansion_state") or "") == "armed":
                        _ek = f"expansion_dispatched:{conv_id}:{int(_ab.get('expansion_round') or 0)}"
                        if not state.get(_ek):
                            from . import smart_router as _sr0, web_relay_store as _wrs0

                            try:
                                _rd0 = _wrs0.resolve_web_relay_dir()
                            except Exception:
                                _rd0 = None
                            _rid0 = str(_ab.get("workspace_relay_id") or conv_id)
                            try:
                                _busy0 = _wrs0.relay_turn_lock_busy(_rid0, _rd0)
                            except Exception:
                                _busy0 = False
                            if not _busy0:
                                _sr0.trigger_collab_job_async({
                                    "session_key": conv_id,
                                    "purpose": "expansion",
                                    "prompt": "expansion review",
                                    "relay_id": _rid0,
                                    "collab_dir": str(_cdir0),
                                    "relay_dir": str(_rd0) if _rd0 else None,
                                    "cwd": str(_ab.get("workspace_cwd") or "") or None,
                                })
                                state[_ek] = 1
                                _save_post_invocation_state(state_path, state)
        except Exception:
            pass

        # Expansion follow-through: if an adjacent idea was queued & popped (active) and
        # the agent is finishing a turn WITHOUT having built it, nudge it to implement now
        # (bounded per item) so queued ideas actually get executed autonomously.
        try:
            if conv_id and conv_id != "default" and not os.environ.get("PYTEST_CURRENT_TEST"):
                import hashlib as _hl2

                from . import collab_blackboard as _cbbc

                _cdirc = _cbbc.resolve_collab_dir()
                _bpc, _ = _cbbc._board_paths(conv_id, _cdirc)
                if _bpc.is_file():
                    _cbbc.advance_active_expansion_if_built(conv_id, base_dir=_cdirc)
                    # Serial drain: if the just-built item cleared expansion_active but more
                    # approved ideas remain queued (e.g. a CIE tree), promote the next one now so
                    # the build nudge below executes it too - instead of stalling at state='queued'.
                    _cbbc.drain_next_expansion_to_active(conv_id, base_dir=_cdirc)
                    _b3 = _cbbc.load_blackboard(conv_id, base_dir=_cdirc)
                    _act = _b3.get("expansion_active")
                    if (
                        isinstance(_act, dict)
                        and str(_act.get("title") or "").strip()
                        and not _cbbc._expansion_stop_reason(_b3)
                    ):
                        _tkey = f"expansion_build:{conv_id}:{_hl2.sha1(str(_act.get('title')).encode()).hexdigest()[:10]}"
                        if int(state.get(_tkey, 0) or 0) < 2:
                            state[_tkey] = int(state.get(_tkey, 0) or 0) + 1
                            _save_post_invocation_state(state_path, state)
                            _files = ", ".join(str(f) for f in (_act.get("files") or [])[:3]) or "choose minimal"
                            return {
                                "terminationBehavior": "force_continue",
                                "injectSteps": [
                                    {
                                        "userMessage": {
                                            "items": [
                                                {
                                                    "text": (
                                                        "[FrostByte Expansion - build now] Implement the queued adjacent "
                                                        f"improvement \"{str(_act.get('title'))[:80]}\" "
                                                        f"({str(_act.get('why') or '')[:160]}) across: {_files}. "
                                                        "Follow existing contract conventions, add/adjust regression "
                                                        "tests, run python -m pytest -q, then install-plugin --no-mcp "
                                                        "and doctor. Do not ask the user; proceed autonomously."
                                                    )
                                                }
                                            ]
                                        }
                                    }
                                ],
                            }
        except Exception:
            pass

        # Post-delivery nudge: the plan is approved and code was written, but the loop
        # can stall at "waiting_main_already_accepted" because the Mid-loop Stage-2 trigger
        # only fires on a SUBSEQUENT tool call. At the END of the turn, if a delivered task
        # has not yet entered review (review_round==0) and no review is already pending, push
        # the agent to run the full test suite and let Stage-2 review proceed - so one prompt
        # reliably reaches test+review instead of freezing right after writing files.
        try:
            if conv_id and conv_id != "default" and not os.environ.get("PYTEST_CURRENT_TEST"):
                import hashlib as _hld

                from . import collab_blackboard as _cbdd

                _cdirD = _cbdd.resolve_collab_dir()
                _bpD, _ = _cbdd._board_paths(conv_id, _cdirD)
                if _bpD.is_file():
                    _bD = _cbdd.load_blackboard(conv_id, base_dir=_cdirD)
                    _approvedD = str(_bD.get("approved_plan_hash") or "").strip()
                    _modsD = _bD.get("modified_files") or []
                    _rrD = int(_bD.get("review_round") or 0)
                    _pw = _bD.get("pending_web_task") if isinstance(_bD.get("pending_web_task"), dict) else {}
                    _review_pending = str(_pw.get("purpose") or "") == "post_fix_review"
                    if _approvedD and _modsD and _rrD == 0 and not _review_pending:
                        _dkey = f"delivery_nudge:{conv_id}:{_hld.sha1(_approvedD.encode()).hexdigest()[:12]}"
                        if int(state.get(_dkey, 0) or 0) < 2:
                            state[_dkey] = int(state.get(_dkey, 0) or 0) + 1
                            _save_post_invocation_state(state_path, state)
                            _nfiles = len(_modsD)
                            return {
                                "terminationBehavior": "force_continue",
                                "injectSteps": [
                                    {
                                        "userMessage": {
                                            "items": [
                                                {
                                                    "text": (
                                                        "[FrostByte post-delivery] Plan approved and "
                                                        f"{_nfiles} file(s) written. Do NOT stop here. "
                                                        "1) Run `python -m pytest -q` and fix until green. "
                                                        "2) Let the Stage-2 review run on the diff. "
                                                        "3) Address any review findings, then finish. "
                                                        "Proceed autonomously; do not ask the user to continue."
                                                    )
                                                }
                                            ]
                                        }
                                    }
                                ],
                            }
        except Exception:
            pass

        # Gate-violation net (runs before stall logic): if the pre-execution
        # debate is live, the plan is NOT approved, and the workspace has dirty
        # files, some mutation path bypassed the PreToolUse deny (unknown tool
        # name / manual edit). Warn loudly, record on the board; never auto-
        # revert (must not destroy user data). Throttled per 60s via board.
        try:
            if conv_id and conv_id != "default":
                from . import collab_blackboard

                cdir_v = collab_blackboard.resolve_collab_dir()
                bpath_v, _ = collab_blackboard._board_paths(conv_id, cdir_v)
                if bpath_v.is_file():
                    board_v = collab_blackboard.load_blackboard(conv_id, base_dir=cdir_v)
                    live_v = (
                        str(board_v.get("debate_status") or "").strip().lower()
                        in collab_blackboard.DEBATE_ACTIVE_STATUSES
                        or bool(board_v.get("plan_debate_log"))
                    )
                    if (
                        live_v
                        and not collab_blackboard.is_plan_approved(board_v)
                        and not board_v.get("escalation_flag")
                        and time.time() - float(board_v.get("gate_violation_warned_at") or 0.0) > 60.0
                    ):
                        ws_v = str(board_v.get("workspace_cwd") or "").strip()
                        if ws_v and Path(ws_v).is_dir():
                            import subprocess as _sp

                            out_v = _sp.run(
                                ["git", "status", "--porcelain"],
                                cwd=ws_v,
                                capture_output=True,
                                text=True,
                                timeout=4,
                            )
                            dirty_v = [ln for ln in (out_v.stdout or "").splitlines() if ln.strip()]
                            if dirty_v:
                                collab_blackboard.update_blackboard(
                                    conv_id,
                                    {
                                        "gate_violation_warned_at": time.time(),
                                        "gate_violation_files": [str(d)[:120] for d in dirty_v[:12]],
                                    },
                                    base_dir=cdir_v,
                                )
                                return {
                                    "injectSteps": [
                                        {
                                            "systemMessage": {
                                                "systemMessage": (
                                                    "[FrostByte Gate Violation] Unsanctioned file mutations detected while the "
                                                    f"pre-execution plan gate is CLOSED ({len(dirty_v)} dirty files: "
                                                    + ", ".join(str(d)[3:].strip() for d in dirty_v[:5])
                                                    + "). These edits are NOT approved work: revert them "
                                                    "(`git restore <file>`; move brand-new files aside) or ask the user to approve an "
                                                    "escalation, then wait for plan_consensus=approved before implementing."
                                                )
                                            }
                                        }
                                    ]
                                }
        except Exception:
            pass

        stop_reason = str(
            data.get("stopReason") or data.get("finishReason") or data.get("terminationReason") or ""
        ).strip().upper()
        if any(tok in stop_reason for tok in _STALL_ABORT_REASONS):
            if conv_id in state:
                state.pop(conv_id, None)
                _save_post_invocation_state(state_path, state)
            return {}

        if _count_post_invocation_tool_calls(data) > 0:
            if conv_id in state:
                state.pop(conv_id, None)
                _save_post_invocation_state(state_path, state)
            return {}

        text = _extract_post_invocation_text(data)
        if not _looks_like_premature_stall(text):
            if conv_id in state:
                state.pop(conv_id, None)
                _save_post_invocation_state(state_path, state)
            try:
                from . import collab_blackboard, web_relay_client, web_relay_store

                cdir = collab_blackboard.resolve_collab_dir()
                bpath, _ = collab_blackboard._board_paths(conv_id, cdir)
                if conv_id and bpath.is_file():
                    board = collab_blackboard.load_blackboard(conv_id, base_dir=cdir)
                    cons_entry = collab_blackboard.compute_tri_consensus(board)
                    # Reliable expansion trigger: once the task is delivered (plan
                    # approved + code written + green/verified test), arm the idea
                    # expansion loop even if the Stage-2 reviewer LGTM stalls, then
                    # dispatch the expansion job here too (so it runs even when the
                    # agent stops without another tool call). Guarded per round.
                    try:
                        _armed = collab_blackboard.maybe_arm_expansion(conv_id, base_dir=cdir)
                        if (
                            isinstance(_armed, dict)
                            and _armed.get("expansion_due")
                            and str(_armed.get("expansion_state") or "") == "armed"
                            and not os.environ.get("PYTEST_CURRENT_TEST")
                        ):
                            _rnd = int(_armed.get("expansion_round") or 0)
                            _ekey = f"expansion_dispatched:{conv_id}:{_rnd}"
                            if not state.get(_ekey):
                                from . import smart_router, web_relay_store

                                _rid = str(_armed.get("workspace_relay_id") or conv_id)
                                _ws = str(_armed.get("workspace_cwd") or "")
                                try:
                                    _rdir = web_relay_store.resolve_web_relay_dir()
                                except Exception:
                                    _rdir = None
                                smart_router.trigger_collab_job_async({
                                    "session_key": conv_id,
                                    "purpose": "expansion",
                                    "prompt": "expansion review",
                                    "relay_id": _rid,
                                    "collab_dir": str(cdir) if cdir else None,
                                    "relay_dir": str(_rdir) if _rdir else None,
                                    "cwd": _ws or None,
                                })
                                state[_ekey] = 1
                                _save_post_invocation_state(state_path, state)
                    except Exception:
                        pass
                    if (str(board.get("last_route") or "") == "tools" or bool(board.get("modified_files"))) and (
                        bool(board.get("requires_post_review"))
                        or (bool(board.get("modified_files")) and cons_entry != "approved")
                    ):
                        pt = board.get("pending_web_task")
                        rev_still_running = False
                        if str(board.get("consensus") or "") == "pending":
                            if isinstance(pt, dict) and pt.get("purpose") == "post_fix_review" and pt.get("task_id"):
                                done_rev = web_relay_client.wait_for_task(str(pt["task_id"]), wait_seconds=6.0)
                                if isinstance(done_rev, dict) and str(done_rev.get("status") or "") == "running":
                                    rev_still_running = True
                                else:
                                    t_chk = web_relay_store.load_task(str(pt["task_id"]))
                                    rev_still_running = isinstance(t_chk, dict) and str(t_chk.get("status") or "") == "running"
                                board = collab_blackboard.load_blackboard(conv_id, base_dir=cdir)
                        gate_key = f"consensus:{conv_id}"
                        cons_now = str(board.get("consensus") or "")
                        if cons_now in ("rejected", "disputed"):
                            gate_retries = int(state.get(gate_key, 0) or 0)
                            if gate_retries < 2:
                                state[gate_key] = gate_retries + 1
                                _save_post_invocation_state(state_path, state)
                                note_txt = str(board.get("helper_summary") or board.get("signoff_note") or "").strip()
                                gate_lbl = "FIX_NEEDED" if cons_now == "rejected" else "DISPUTED"
                                gate_who = "Web Relay reviewer rejected this patch" if cons_now == "rejected" else (
                                    f"3-Engineer consensus is DISPUTED (Executor={bool(board.get('executor_verified'))}, "
                                    f"Reviewer={board.get('reviewer_signoff')}, Helper={board.get('helper_signoff')})"
                                )
                                return {
                                    "terminationBehavior": "force_continue",
                                    "injectSteps": [
                                        {
                                            "userMessage": {
                                                "items": [
                                                    {
                                                        "text": (
                                                            f"[FrostByte 3-Engineer Consensus Gate | {gate_lbl} round={board.get('review_round')}] "
                                                            f"{gate_who}. Address the issues below, re-run verification, "
                                                            f"and re-verify before finalizing:\n{note_txt}"
                                                        )
                                                    }
                                                ]
                                            }
                                        }
                                    ],
                                }
                        elif cons_now == "pending" and rev_still_running:
                            pend_key = f"consensus_wait:{conv_id}"
                            pend_retries = int(state.get(pend_key, 0) or 0)
                            if pend_retries < 1:
                                state[pend_key] = pend_retries + 1
                                _save_post_invocation_state(state_path, state)
                                return {
                                    "terminationBehavior": "force_continue",
                                    "injectSteps": [
                                        {
                                            "userMessage": {
                                                "items": [
                                                    {
                                                        "text": (
                                                            "[FrostByte 3-Engineer Consensus Gate | REVIEW_IN_PROGRESS] "
                                                            f"Stage-2 Web Relay post-fix review (`task_id={pt.get('task_id')}`) is still completing. "
                                                            "Check/await team consensus (`fb_web_status` or final verification) before reporting final results to the user."
                                                        )
                                                    }
                                                ]
                                            }
                                        }
                                    ],
                                }
                        elif cons_now in ("pending", "error") and not rev_still_running and (
                            str(board.get("helper_signoff") or "pending") != "approved"
                            or not bool(board.get("executor_verified"))
                        ):
                            from . import smart_router
                            from .state_store import resolve_mitm_dir

                            mdir_env = (os.environ.get("FROSTBYTE_MITM_DIR") or "").strip()
                            mdir_fg: Path | None = Path(mdir_env) if mdir_env else (None if os.environ.get("PYTEST_CURRENT_TEST") else resolve_mitm_dir())
                            t_info = board.get("last_test_summary") if isinstance(board.get("last_test_summary"), dict) else {}
                            exec_ok = bool(board.get("executor_verified")) or (t_info.get("exit_code") == 0) or bool(t_info.get("verified"))
                            t_desc = f"{t_info.get('command') or ''} ({t_info.get('summary') or ''})".strip() or "none"
                            mod_f = ", ".join(str(x) for x in (board.get("modified_files") or [])[-6:]) or "(none)"
                            hlp_fg = smart_router.verify_consensus_with_helper(
                                primary_goal=str(board.get("primary_goal") or board.get("goal_summary") or ""),
                                diff_summary=f"Modified: {mod_f} | Response: {text[:240]}",
                                test_summary=t_desc,
                                test_verified=exec_ok,
                                reviewer_note=str(board.get("signoff_note") or board.get("reviewer_summary") or ""),
                                mitm_dir=mdir_fg,
                            )
                            hlp_so = str(hlp_fg.get("signoff") or "approved")
                            hlp_nt = str(hlp_fg.get("note") or "")
                            next_cons = collab_blackboard.compute_tri_consensus(
                                {
                                    "executor_verified": exec_ok,
                                    "reviewer_signoff": board.get("reviewer_signoff") or "pending",
                                    "helper_signoff": hlp_so,
                                    "consensus": cons_now,
                                }
                            )
                            collab_blackboard.set_consensus_state(
                                conv_id,
                                consensus=next_cons,
                                approved_diff_hash=(str(board.get("last_observed_diff_hash") or "") if next_cons == "approved" else ""),
                                executor_verified=exec_ok,
                                helper_signoff=hlp_so,
                                helper_summary=hlp_nt,
                                base_dir=cdir,
                            )
                            try:
                                web_relay_store.append_auto_route_log(
                                    {
                                        "conversation_id": conv_id,
                                        "route": "finish_gate_helper",
                                        "reason": f"exec={exec_ok}:hlp={hlp_so}",
                                        "model": smart_router.DEFAULT_HELPER_ROUTER_MODEL,
                                        "injected": hlp_so == "objected",
                                        "prompt_preview": hlp_nt[:180],
                                        "router_source": hlp_fg.get("source") or "helper_llm",
                                        "outcome": ("blocked" if hlp_so == "objected" else "approved"),
                                    }
                                )
                            except Exception:
                                pass
                            if hlp_so == "objected" or next_cons in ("rejected", "disputed") or not exec_ok:
                                gate_retries = int(state.get(gate_key, 0) or 0)
                                if gate_retries < 2:
                                    state[gate_key] = gate_retries + 1
                                    _save_post_invocation_state(state_path, state)
                                    badge_fg = collab_blackboard.format_consensus_badge(
                                        collab_blackboard.load_blackboard(conv_id, base_dir=cdir)
                                    )
                                    return {
                                        "terminationBehavior": "force_continue",
                                        "injectSteps": [
                                            {
                                                "userMessage": {
                                                    "items": [
                                                        {
                                                            "text": (
                                                                f"[FrostByte Helper Finish Gate | BLOCKED] {badge_fg} "
                                                                f"Helper (gemini-3.5-flash-lite) refused finish approval "
                                                                f"(executor_verified={exec_ok}): {hlp_nt}. "
                                                                "Complete/verify the work and re-run tests before stopping."
                                                            )
                                                        }
                                                    ]
                                                }
                                            }
                                        ],
                                    }
                        elif gate_key in state or f"consensus_wait:{conv_id}" in state:
                            state.pop(gate_key, None)
                            state.pop(f"consensus_wait:{conv_id}", None)
                            _save_post_invocation_state(state_path, state)
                    if bool(board.get("task_active")):
                        collab_blackboard.update_blackboard(conv_id, {"task_active": False}, base_dir=cdir)
            except Exception:
                pass
            return {}

        retries = state.get(conv_id, 0)
        if retries >= cfg.anti_stall_max_retries:
            state.pop(conv_id, None)
            _save_post_invocation_state(state_path, state)
            return {}

        state[conv_id] = retries + 1
        _save_post_invocation_state(state_path, state)
        return {
            "terminationBehavior": "force_continue",
            "injectSteps": [
                {
                    "userMessage": {
                        "items": [
                            {
                                "text": "Continue and execute the next concrete tool call or provide the final answer directly."
                            }
                        ]
                    }
                }
            ],
        }
    except Exception:
        return {}


def handle_hook_stdin(raw_input: str, *, config: Config | None = None) -> str:
    """Parse raw stdin JSON (stripping optional UTF-8 BOM) and return JSON output."""
    cleaned = raw_input.lstrip("\ufeff").strip()
    if not cleaned:
        return json.dumps({"decision": "allow"})
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        return json.dumps({"decision": "allow"})
    if not isinstance(payload, dict):
        return json.dumps({"decision": "allow"})

    event_name = str(payload.get("hookEventName") or payload.get("hook_event_name") or "").strip()
    if event_name == "SessionStart":
        return json.dumps(handle_session_start(payload, config=config), ensure_ascii=False)
    if event_name == "PreInvocation":
        return json.dumps(handle_pre_invocation(payload, config=config), ensure_ascii=False)
    if event_name == "PostInvocation":
        return json.dumps(handle_post_invocation(payload, config=config), ensure_ascii=False)

    try:
        response = process_hook_payload(payload, config=config)
    except Exception:
        response = {"decision": "allow"}
    return json.dumps(response, ensure_ascii=False)


def _read_hook_stdin_dict() -> dict[str, Any] | None:
    reconf = getattr(sys.stdout, "reconfigure", None)
    if reconf:
        try:
            reconf(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    cleaned = raw.lstrip("\ufeff").strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def pre_invocation_main() -> int:
    """PreInvocation hook CLI entrypoint: reads stdin, writes injectSteps JSON, always exits 0."""
    payload = _read_hook_stdin_dict()
    sys.stdout.write(json.dumps(handle_pre_invocation(payload), ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def post_invocation_main() -> int:
    """PostInvocation hook CLI entrypoint: reads stdin, writes anti-stall JSON, always exits 0."""
    payload = _read_hook_stdin_dict()
    sys.stdout.write(json.dumps(handle_post_invocation(payload), ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def session_start_main() -> int:
    """SessionStart hook CLI entrypoint: reads stdin, writes injectSteps JSON, always exits 0."""
    payload = _read_hook_stdin_dict()
    sys.stdout.write(json.dumps(handle_session_start(payload), ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def main() -> int:
    """Hook CLI entrypoint: reads stdin, writes stdout JSON, always exits 0 (fail-open)."""
    reconf = getattr(sys.stdout, "reconfigure", None)
    if reconf:
        try:
            reconf(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass
    raw = sys.stdin.read()
    sys.stdout.write(handle_hook_stdin(raw) + "\n")
    sys.stdout.flush()
    return 0
