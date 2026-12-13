"""PreToolUse stdin/stdout JSON hook protocol handler for Antigravity & Gemini CLI."""

from __future__ import annotations

from datetime import datetime, timezone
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


def _valid_session_id(payload: dict[str, Any]) -> str:
    conv_id = str(payload.get("conversationId") or payload.get("session_id") or "").strip()
    return conv_id if re.fullmatch(r"[A-Za-z0-9_-]{4,64}", conv_id) else ""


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


def _record_session_edit_guard(cfg: Config, sid: str) -> None:
    if not sid or not cfg.guard_tool_loops:
        return
    path = _session_guard_cache_path(cfg, sid)
    state = _load_session_guard(path)
    state["last_edit_ts"] = time.time()
    state["ledger_offset"] = _ledger_byte_size(cfg.ledger_path)
    state["discovery_streak"] = 0
    state["discovery_calls"] = {}
    _save_session_guard(path, state)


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
            _record_session_edit_guard(cfg, sid)
            for ed in (args.get("edits") or []):
                if isinstance(ed, dict) and ed.get("path"):
                    _invalidate_session_reads(cfg, sid, str(ed["path"]))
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
        cwd_arg = str(args.get("Cwd") or args.get("cwd") or "").strip()
        destructive_decision = _check_destructive_command(cfg, cmd)
        if destructive_decision is not None:
            return destructive_decision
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
        _record_session_edit_guard(cfg, sid)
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
        "Write: edit_file or frostbyte edit (avoid full-file write_file overwrite)."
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
        conv_id = str(
            data.get("conversationId")
            or data.get("trajectoryId")
            or data.get("cascadeId")
            or data.get("sessionId")
            or data.get("session_id")
            or "default"
        ).strip() or "default"
        state_path = _post_invocation_state_path(cfg)
        state = _load_post_invocation_state(state_path)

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
    if event_name == "PostInvocation":
        return json.dumps(handle_post_invocation(payload, config=config), ensure_ascii=False)

    try:
        response = process_hook_payload(payload, config=config)
    except Exception:
        response = {"decision": "allow"}
    return json.dumps(response, ensure_ascii=False)


def post_invocation_main() -> int:
    """PostInvocation hook CLI entrypoint: reads stdin, writes anti-stall JSON, always exits 0."""
    reconf = getattr(sys.stdout, "reconfigure", None)
    if reconf:
        try:
            reconf(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    cleaned = raw.lstrip("\ufeff").strip()
    payload: dict[str, Any] | None = None
    if cleaned:
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = None
    sys.stdout.write(json.dumps(handle_post_invocation(payload), ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def session_start_main() -> int:
    """SessionStart hook CLI entrypoint: reads stdin, writes injectSteps JSON, always exits 0."""
    reconf = getattr(sys.stdout, "reconfigure", None)
    if reconf:
        try:
            reconf(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    cleaned = raw.lstrip("\ufeff").strip()
    payload: dict[str, Any] | None = None
    if cleaned:
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = None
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
