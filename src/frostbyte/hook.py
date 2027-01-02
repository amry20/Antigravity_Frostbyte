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
from stat import S_ISREG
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

        if _cb.architecture_mode() != "collaboration":
            # Verifier architecture has no plan-vote gate to resolve;
            # a stale collaboration board must never gate this session.
            return ""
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
    if not conv_id:
        conv_id = str(
            os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or os.environ.get("CLAUDE_CONVERSATION_ID")
            or ""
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
    r"\b(?:pytest|unittest|cargo\s+(?:test|build|check)|npm\s+(?:test|run\s+build)|go\s+test|"
    r"vitest|jest|py_compile|install-plugin|dotnet\s+(?:test|build)|"
    r"idf\.py\s+(?:build|flash|app|bootloader)|cmake\s+--build|pio\s+run|ninja|tsc|mypy|ruff\s+check)\b",
    re.IGNORECASE,
)
_PY_MUTATION_RE = re.compile(
    r"(?i)(?:write_text|write_bytes|open\s*\([^)]*['\"][wax+]|unlink\s*\(|rmtree\s*\("
    r"|os\.(?:remove|rename|replace|mkdir|makedirs)\s*\(|shutil\.(?:rmtree|move|copy)\w*\s*\("
    r"|Path\([^)]*\)\.(?:touch|write_text|write_bytes|unlink|mkdir|rename|replace)\s*\("
    r"|mkdir\s*\(|\.rename\s*\(|\.commit\s*\(|git\s+(?:add|commit|push))"
)
_READONLY_MCP_TOOL_NAMES = frozenset(
    {"fb_read_slices", "fb_batch_search", "fb_search", "fb_stats"}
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


def record_compaction_epoch(
    cache_dir: Path | None = None,
    *,
    ts: float | None = None,
    sid: str = "",
) -> None:
    """Mark a context compaction boundary so pre-compaction reads are no longer dedup-blocked
    and the matching Head-Shot resolver session can compact in sync with the main session.
    """
    target_cache = cache_dir if cache_dir is not None else Config.from_env().cache_dir
    epoch_path = _compact_epoch_path(target_cache)
    prev_epoch = 0.0
    prev_global = 0.0
    by_sid: dict[str, float] = {}
    if epoch_path.is_file():
        try:
            prev_data = json.loads(epoch_path.read_text(encoding="utf-8"))
            if isinstance(prev_data, dict):
                prev_epoch = float(prev_data.get("ts", 0.0) or 0.0)
                prev_global = float(prev_data.get("global_ts", 0.0) or 0.0)
                raw_by_sid = prev_data.get("by_sid")
                if isinstance(raw_by_sid, dict):
                    for k, v in raw_by_sid.items():
                        ks = str(k or "").strip()
                        if ks:
                            try:
                                by_sid[ks] = float(v or 0.0)
                            except (TypeError, ValueError):
                                pass
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            prev_epoch = 0.0
            prev_global = 0.0
            by_sid = {}
    stamp = float(max(time.time(), datetime.now(timezone.utc).timestamp()) + 1e-5 if ts is None else ts)
    if ts is None and stamp <= prev_epoch:
        stamp = prev_epoch + 1e-5
    sid_clean = str(sid or "").strip()
    if sid_clean:
        by_sid[sid_clean] = max(by_sid.get(sid_clean, 0.0), stamp)
        if len(by_sid) > 64:
            keep_items = sorted(by_sid.items(), key=lambda kv: kv[1], reverse=True)[:64]
            by_sid = dict(keep_items)
        new_global = prev_global
    else:
        new_global = max(prev_global, stamp)
    payload: dict[str, Any] = {
        "ts": max(prev_epoch, stamp),
        "global_ts": new_global,
        "by_sid": by_sid,
    }
    try:
        epoch_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = epoch_path.with_name(f".{epoch_path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, epoch_path)
    except OSError:
        pass
    if sid_clean:
        try:
            from . import headshot_anti_reread as _hs_ar

            _ar_ddir = target_cache.parent if target_cache.name == "cache" else None
            _hs_ar.invalidate_delivered_evidence(
                sid=sid_clean,
                reason="context_compacted",
                data_dir=_ar_ddir,
            )
        except Exception:
            pass


def get_compaction_epoch_for_sid(cache_dir: Path | None = None, *, sid: str = "") -> float:
    """Return the latest compaction epoch timestamp applicable to *sid* (0.0 if none)."""
    target_cache = cache_dir if cache_dir is not None else Config.from_env().cache_dir
    epoch_path = _compact_epoch_path(target_cache)
    if not epoch_path.is_file():
        return 0.0
    try:
        data = json.loads(epoch_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return 0.0
        ts_all = float(data.get("ts", 0.0) or 0.0)
        global_ts = float(data.get("global_ts", 0.0) or 0.0)
        raw_by_sid = data.get("by_sid")
        by_sid = raw_by_sid if isinstance(raw_by_sid, dict) else {}
        sid_clean = str(sid or "").strip()
        if not sid_clean:
            return ts_all
        if sid_clean in by_sid:
            return max(float(by_sid.get(sid_clean, 0.0) or 0.0), global_ts)
        if by_sid:
            return global_ts
        return ts_all
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return 0.0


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


def _invalidate_all_session_reads(cfg: Config, sid: str) -> None:
    if not sid:
        return
    cache_path = _session_read_cache_path(cfg, sid)
    if _load_session_reads(cache_path):
        _save_session_reads(cache_path, {})


def _check_and_record_turn_read_budget(
    cfg: Config,
    *,
    sid: str,
    tool_name: str,
    is_mcp: bool,
    file_path: Path,
    start_line: int | None,
    end_line: int | None,
    step_idx: int | None,
    existing_overwrite: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Enforce a cumulative per-turn byte budget across parallel read_file/view_file calls.

    Allows the first read of a turn unconditionally (subject to per-file guards),
    then trims or denies excess parallel reads in the same turn burst so 3x parallel
    reads cannot smuggle 60-80 KB into the permanent prompt cache in one turn.
    """
    budget = int(getattr(cfg, "guard_read_turn_max_bytes", 0) or 0)
    if budget <= 0 or not sid or is_mcp or tool_name not in {"read_file", "view_file"}:
        return None
    if file_path.suffix.lower() in _NON_TEXT_SUFFIXES or not file_path.is_file():
        return None

    eff_start = start_line
    eff_end = end_line
    if isinstance(existing_overwrite, dict):
        if isinstance(existing_overwrite.get("StartLine"), int):
            eff_start = existing_overwrite["StartLine"]
        if isinstance(existing_overwrite.get("EndLine"), int):
            eff_end = existing_overwrite["EndLine"]

    if isinstance(eff_start, int) and isinstance(eff_end, int) and eff_start >= 1 and eff_end >= eff_start:
        est_bytes = _slice_byte_size_up_to(file_path, eff_start, eff_end, budget + 1)
    else:
        est_bytes = _file_byte_size(file_path)
    if est_bytes is None or est_bytes <= 0:
        return None

    cache_path = _session_read_cache_path(cfg, sid)
    lock_path = cache_path.with_suffix(".lock")
    try:
        from contextlib import nullcontext
        from .collab_blackboard import file_flock
        lock_cm = file_flock(lock_path, timeout_sec=2.0)
    except Exception:
        from contextlib import nullcontext
        lock_cm = nullcontext()

    def _run_budget_check() -> dict[str, Any] | None:
        entries = _load_session_reads(cache_path)
        now = time.time()
        tb = entries.get("__turn_budget__")
        same_turn = False
        if isinstance(tb, dict):
            prev_ts = float(tb.get("ts", 0.0) or 0.0)
            prev_step = tb.get("step_idx")
            if step_idx is not None and isinstance(prev_step, int):
                same_turn = (prev_step == step_idx) and (0.0 <= now - prev_ts <= 30.0)
            else:
                same_turn = 0.0 <= now - prev_ts <= 4.0
        used = int(tb.get("bytes", 0) or 0) if (same_turn and isinstance(tb, dict)) else 0

        if used == 0 or used + est_bytes <= budget:
            entries["__turn_budget__"] = {"ts": now, "step_idx": step_idx, "bytes": used + est_bytes}
            _save_session_reads(cache_path, entries)
            return None

        remaining = max(0, budget - used)
        if remaining >= 2048 and _effective_auto_slice_read(cfg):
            s_line = eff_start if isinstance(eff_start, int) and eff_start >= 1 else 1
            e_line = eff_end if isinstance(eff_end, int) and eff_end >= s_line else (s_line + cfg.guard_read_max_lines - 1)
            fitted = _fit_slice_end_to_bytes(file_path, s_line, e_line, remaining)
            if fitted is not None and fitted >= s_line:
                fitted_bytes = _slice_byte_size_up_to(file_path, s_line, fitted, remaining + 1) or remaining
                entries["__turn_budget__"] = {"ts": now, "step_idx": step_idx, "bytes": used + fitted_bytes}
                _save_session_reads(cache_path, entries)
                return {
                    "decision": "allow",
                    "overwrite": {"StartLine": s_line, "EndLine": fitted},
                }

        return {
            "decision": "deny",
            "reason": (
                f"Per-turn read budget ({budget:,} B) reached ({used:,} B already read in this turn). "
                "Use `fb_read_slices(requests=[{\"path\": ..., \"outline\": true}])` or `symbol=...`, "
                "or read the remaining file in the next turn."
            ),
        }

    try:
        with lock_cm:
            return _run_budget_check()
    except TimeoutError:
        return _run_budget_check()


def _reconcile_turn_budget_dedup(
    cfg: Config,
    *,
    sid: str,
    tool_name: str,
    abs_path: str,
    args: dict[str, Any],
    step_idx: int | None,
    turn_decision: dict[str, Any],
) -> dict[str, Any]:
    """Update session read dedup after a turn-budget override or denial.

    - On ``deny``: remove the stale recorded read so a future retry is allowed.
    - On narrowed ``allow`` (``overwrite``): replace the un-narrowed entry with the
      actual narrowed slice so an identical repeat within TTL is still deduped.
    """
    _invalidate_session_reads(cfg, sid, abs_path)
    if turn_decision.get("decision") == "allow" and isinstance(turn_decision.get("overwrite"), dict):
        narrowed_args = {**args, **turn_decision["overwrite"]}
        _check_and_record_session_read(
            cfg,
            sid=sid,
            tool_name=tool_name,
            abs_path=abs_path,
            args=narrowed_args,
            step_idx=step_idx,
        )
    return turn_decision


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
    fingerprint_limit = 1024 * 1024
    try:
        st = file_path.stat()
        if not S_ISREG(st.st_mode) or st.st_size > fingerprint_limit:
            return None
        with file_path.open("rb") as handle:
            content = handle.read(fingerprint_limit + 1)
        if len(content) != st.st_size or file_path.stat().st_mtime_ns != st.st_mtime_ns:
            return None
        fingerprint = hashlib.sha256(content).hexdigest()
    except OSError:
        return None

    norm_path = _normalize_path(abs_path)
    rng_key = _read_range_key(tool_name, args)
    key = f"{norm_path}|{rng_key}"
    cache_path = _session_read_cache_path(cfg, sid)
    entries = _load_session_reads(cache_path)
    now = time.time()
    compact_ts = _get_compaction_epoch_ts(cfg)
    # A prior full read may have been condensed. Dedup only the exact range.
    prev = entries.get(key)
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
            and prev.get("fingerprint") == fingerprint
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
        "fingerprint": fingerprint,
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
        "dirty_src_files": [],
        "last_test_ts": 0.0,
    }
    if not path.is_file():
        return default_state
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _loaded = {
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
                "dirty_src_files": (
                    [str(p) for p in data["dirty_src_files"] if isinstance(p, str) and p.strip()][-25:]
                    if isinstance(data.get("dirty_src_files"), list)
                    else []
                ),
                "last_test_ts": float(data.get("last_test_ts", 0.0) or 0.0),
            }
            return _reset_stale_session_guard(_loaded)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass
    return default_state


def _reset_stale_session_guard(state: dict[str, Any]) -> dict[str, Any]:
    """Lapse guard streaks from a previous sitting.

    Discovery/circuit streaks describe one continuous burst; carrying
    them across a long idle gap blocks the first innocent call of the
    next sitting. TTL: FROSTBYTE_GUARD_SESSION_TTL (default 300s).
    """
    try:
        ttl = max(0, int(os.environ.get("FROSTBYTE_GUARD_SESSION_TTL") or 300))
    except ValueError:
        ttl = 300
    if ttl <= 0:
        return state
    newest = max(
        float(state.get("last_tool_sig_epoch") or 0.0),
        float(state.get("prev_tool_sig_epoch") or 0.0),
        float(state.get("last_edit_ts") or 0.0),
    )
    calls = state.get("discovery_calls") if isinstance(state.get("discovery_calls"), dict) else {}
    for v in calls.values():
        if isinstance(v, dict):
            newest = max(newest, float(v.get("ts") or 0.0))
    if newest > 0.0 and (time.time() - newest) > ttl:
        state = dict(state)
        state["discovery_streak"] = 0
        state["discovery_calls"] = {}
        state["last_tool_sig"] = ""
        state["prev_tool_sig"] = ""
        state["no_diff_tool_turns"] = 0
    return state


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
liveness - a silent/degraded reviewer cannot freeze the writer.
"""
    if not sid or sid == "default":
        return None
    try:
        from . import collab_blackboard

        cdir = collab_blackboard.resolve_collab_dir()
        bpath, _ = collab_blackboard._board_paths(sid, cdir)
        if not bpath.is_file():
            return None
        board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
        if collab_blackboard.architecture_mode() != "collaboration":
            # Verifier architecture (default): no blind/challenger votes
            # exist to wait for. Plan consensus/sign-off state from a
            # collaboration-era board must never freeze file edits.
            return None
        _sync_verification_execution(sid, cdir, board)
        board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
        plan_cons = collab_blackboard.compute_plan_consensus(board)
        plan_round = int(board.get("plan_negotiation_round") or 0)
        if plan_cons == "approved":
            # Approved pre-execution plan opens the write-lock. A still-running read-only
            # reviewer audit/QA job must not re-block the executor from applying the fix.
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
            pt_chk = board.get("pending_collab_job") or board.get("pending_web_task")
            pt_created = float(pt_chk.get("created_at") or 0.0) if isinstance(pt_chk, dict) and pt_chk else 0.0
            pt_running = isinstance(pt_chk, dict) and bool(pt_chk) and str(pt_chk.get("status") or "running") == "running"
            pt_expired = bool(
                pt_running
                and pt_created > 0.0
                and (time.time() - pt_created) >= float(collab_blackboard.DEFAULT_PENDING_TASK_TTL_SECONDS)
            )
            pt_live = bool(pt_running and not pt_expired)
            if plan_cons != "rejected" and hv == "pending" and rv == "pending":
                if not pt_running:
                    if (
                        not debate_live
                        and not str(board.get("plan_hash") or "").strip()
                        and not str(board.get("plan_objection_note") or "").strip()
                        and not (board.get("plan_open_objections") or [])
                    ):
                        return None
                elif pt_expired and not debate_live:
                    return None
            # Deadlock escape hatch: a debate with no live worker, no fresh open
            # objections, and an idle age past DEFAULT_PENDING_TASK_TTL_SECONDS
            # (or an expired background job) must not freeze file edits forever.
            if (
                plan_cons != "rejected"
                and not pt_live
                and not collab_blackboard.active_open_objections(board)
            ):
                _board_ts = float(board.get("updated_at") or board.get("created_at") or 0.0)
                _idle_age = (time.time() - _board_ts) if _board_ts > 0.0 else 0.0
                if pt_expired or _idle_age >= float(collab_blackboard.DEFAULT_PENDING_TASK_TTL_SECONDS):
                    return None
            pending_roles = [
                r
                for r in (("reviewer", "executor") if collab_blackboard.quality_mode() else ("helper", "reviewer", "executor"))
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
                        for _a, _r in (("helper", "helper"), ("challenger", "reviewer"), ("main", "executor")):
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
                            for _a in ("challenger", "helper", "main"):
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
        pt = board.get("pending_collab_job") or board.get("pending_web_task")
        if not isinstance(pt, dict) or str(pt.get("status") or "") != "running":
            return None
        pt_purpose = str(pt.get("purpose") or "")
        last_route = str(board.get("last_route") or "")
        if pt_purpose == "plan":
            pass
        elif last_route == "hybrid_pack" and pt_purpose in ("qa", "hybrid_pack", "needs_context"):
            pass
        else:
            return None
        created = float(pt.get("created_at") or 0.0)
        if created > 0.0 and (time.time() - created) >= float(collab_blackboard.DEFAULT_PENDING_TASK_TTL_SECONDS):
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

        if collab_blackboard.architecture_mode() != "collaboration":
            return ""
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
            "a degraded reviewer, or an exhausted challenge budget never blocks your writes.\n"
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
    mdir: Path | None = None,
) -> bool:
    """Quality gate held approval after unanimous votes: dispatch a targeted
    debate step immediately instead of waiting for the next poll/goal cycle.

    Throttled (45s) and skipped while a collab job is already running, so
    repeated tool calls cannot storm the reviewer. The debate loop's
    scheduler routes the turn to the weakest actor (confidence/grounding/
    unverified claims).
    """
    from . import collab_blackboard, smart_router

    try:
        votes_agree = all(
            str(board.get(f"{r}_plan_vote") or "").strip().lower() == "agree"
            for r in ("helper", "reviewer", "executor")
        )
        if not votes_agree:
            return False
        pt = board.get("pending_collab_job") or board.get("pending_web_task")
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
        _diag_hint = f" Stall diagnosis: {_diag.get('summary')}." if isinstance(_diag, dict) and _diag.get("stalled") else ""
        job = {
            "session_key": sid,
            "purpose": "plan",
            "prompt": (
                f"[FrostByte Quality Gate Hold | status={gate}] Continue the pre-execution debate: "
                f"the quality gate is unmet (confidence/grounding/unverified claims). Run targeted verification turns.{_diag_hint}"
            ),
            "debate_enabled": True,
            "max_hops": 4,
            "max_hops_cap": 8,
            "timeout": 90,
            "collab_dir": str(cdir) if cdir else None,
            "mitm_dir": str(mdir) if mdir else None,
            "cwd": str(ws_cwd) if ws_cwd else None,
        }
        try:
            collab_blackboard.update_blackboard(
                sid,
                {"pending_collab_job": {"purpose": "plan", "prompt_preview": job["prompt"][:280],
                                        "hops_used": 1, "max_hops": 4, "status": "running",
                                        "created_at": time.time()}},
                base_dir=cdir,
            )
        except Exception:
            pass
        ok = bool(smart_router.trigger_collab_job_async(job, allow_subprocess=True))
        if not ok:
            try:
                collab_blackboard.update_blackboard(sid, {"pending_collab_job": {}}, base_dir=cdir)
            except Exception:
                pass
        return ok
    except Exception:
        return False


_GIT_COMMIT_CMD_RE = re.compile(
    r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*git(?:\s+(?:-C|-c|--git-dir|--work-tree)\s+(?:\"[^\"]+\"|'[^']+'|\S+))*\s+commit\b",
    re.IGNORECASE,
)


def _is_real_git_commit_command(cmd: str) -> bool:
    """Return True only when a shell segment actually invokes `git ... commit`.

    Prevents false-positive blocks when `git commit` appears inside quoted
    arguments of other commands (e.g. `plan-vote --reasoning`, `pytest`, `echo`).
    """
    if not cmd or "git" not in cmd.lower() or "commit" not in cmd.lower():
        return False
    for seg in re.split(r"(?:&&|\|\||[;\n|])", cmd):
        if _GIT_COMMIT_CMD_RE.match(seg):
            return True
    return False


def _check_git_commit_consensus_lock(sid: str, cmd: str) -> dict[str, Any] | None:
    """Block `git commit` when requires_post_review is active and not yet verified/approved."""
    if not sid or sid == "default" or not _is_real_git_commit_command(cmd):
        return None
    try:
        from . import collab_blackboard

        cdir = collab_blackboard.resolve_collab_dir()
        bpath, _ = collab_blackboard._board_paths(sid, cdir)
        if not bpath.is_file():
            return None
        board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
        if bool(board.get("escalation_flag")):
            return None
        accepted_ok = bool(str(board.get("accepted_at") or "").strip())
        rev_signoff, hlp_signoff = collab_blackboard.effective_signoffs(board)
        explicitly_blocked = rev_signoff in ("rejected", "objected") or hlp_signoff == "objected"
        if (bool(board.get("requires_post_review")) or bool(board.get("modified_files"))) and collab_blackboard.compute_tri_consensus(board) != "approved":
            explicit_commit_with_exec_rev_ok = (
                bool(board.get("executor_verified"))
                and rev_signoff == "approved"
                and bool(re.search(r"\bcommit\b", str(board.get("goal_summary") or ""), re.IGNORECASE))
            )
            if not explicit_commit_with_exec_rev_ok and not (accepted_ok and not explicitly_blocked):
                badge = collab_blackboard.format_consensus_badge(board)
                return {
                    "decision": "deny",
                    "reason": f"Blocked git commit: fresh explicit reviewer/helper objection stands ({badge}). Resolve it, or re-run frostbyte accept after fixing it -- accept PASS lapses objections raised before it.",
                }
        # Definition of done: a session with actual work is not "done" until the
        # external verifier ran the tests (`frostbyte accept`). Confidence and
        # consensus alone are not evidence.
        has_work = bool(board.get("plan_hash")) or bool(board.get("modified_files")) or bool(
            board.get("requires_post_review")
        )
        if has_work and not accepted_ok:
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
    if file_paths:
        from .ponytail_tools import _SRC_EXTS, is_test_source_path

        dirty = [str(p) for p in (state.get("dirty_src_files") or []) if str(p).strip()]
        for fp in file_paths:
            fps = str(fp).strip().replace("\\", "/")
            if not fps or is_test_source_path(fps):
                continue
            if Path(fps).suffix.lower() in _SRC_EXTS and fps not in dirty:
                dirty.append(fps)
        state["dirty_src_files"] = dirty[-25:]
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
            # A new edit invalidates any earlier accept PASS: stale
            # accepted_at must not bless unverified new work.
            if cur.get("accepted_at"):
                patch_b["accepted_at"] = ""
                patch_b["accept_report"] = {}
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


_CONSECUTIVE_DEDUP_EXEMPT_TOOLS = frozenset({"command_status"})
_NO_DIFF_EXEMPT_TOOLS = frozenset(
    {
        "command_status",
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

    is_fb_apply_dry = bool(args.get("dry_run")) or (
        isinstance(args.get("batch_replace"), dict) and bool(args["batch_replace"].get("dry_run"))
    )
    is_write_tool = (tool_name in _WRITE_TOOL_NAMES) or (tool_name == "fb_apply_edits" and not is_fb_apply_dry)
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
        or tool_name in _READ_TOOL_NAMES
        or tool_name in _DISCOVERY_TOOL_NAMES
        or (readonly_goal and not is_write_tool)
    )

    # Terminal Gate removed (2026-12-20): consensus=approved/LGTM is a
    # recorded state, never a lock. It previously denied every further
    # non-write tool in the turn, deadlocking closing work (score
    # computation, suite re-run, accept, commit, install-plugin) after
    # approval. Only deterministic safety gates may deny tools.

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
        # Progress is not only a working-tree diff (2026-12-20): read-only
        # analysis (score computation, artifact comparison, suite runs)
        # legitimately produces new tool results for many turns without
        # touching the tree, and the old diff-only counter blocked exactly
        # that closing work. Only an identical tool call repeated with
        # identical arguments and no diff change is a real loop; any new
        # tool/arguments is new information and resets the streak.
        prev_hash = str(state.get("last_diff_hash") or "")
        prev_sig = str(state.get("last_tool_sig") or "")
        if diff_hash and diff_hash != prev_hash:
            state["no_diff_tool_turns"] = 0
            state["last_diff_hash"] = diff_hash
        elif prev_sig and prev_sig == sig:
            no_diff_turns = int(state.get("no_diff_tool_turns", 0) or 0) + 1
            state["no_diff_tool_turns"] = no_diff_turns
            max_turns = int(getattr(cfg, "guard_max_no_diff_turns", 16) or 0)
            if max_turns > 0 and no_diff_turns >= max(2, max_turns):
                _save_session_guard(path, state)
                return {
                    "decision": "deny",
                    "reason": (
                        f"Circuit breaker: identical tool call (`{tool_name}` with identical arguments) "
                        f"repeated {no_diff_turns} times without any working tree diff change "
                        f"(limit={max_turns}). Reuse the prior output, change the arguments, "
                        "or pivot to a different action; read-only analysis with new "
                        "arguments is not blocked."
                    ),
                }
        else:
            # First occurrence of a new call: streak of 1, never a deny by
            # itself (effective limit is at least 2 identical repeats).
            state["no_diff_tool_turns"] = 1
            if diff_hash:
                state["last_diff_hash"] = diff_hash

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
            pending_task = board.get("pending_collab_job") or board.get("pending_web_task")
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


_WIN_HOOK_B64_MAX_CHARS = 6000


def _write_hook_cmd_file(data_dir: Path, cmd: str) -> Path:
    """Persist an oversized hook command to a temporary UTF-8 file to avoid WinError 206."""
    import uuid

    tmp_dir = Path(data_dir) / "cmd_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    # Opportunistically clean stale temp files older than 1 hour.
    cutoff = time.time() - 3600.0
    try:
        for old in tmp_dir.glob("fb_hook_*.cmd"):
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass
    out_path = tmp_dir / f"fb_hook_{uuid.uuid4().hex}.cmd"
    out_path.write_text(cmd, encoding="utf-8")
    return out_path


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


_LIGHTWEIGHT_PASSTHROUGH_CMD_RE = re.compile(
    r"^\s*(?:"
    r"(?:pwd|Get-Location|gl|hostname|whoami|Get-Date)\s*$"
    r"|(?:cd|Set-Location|sl)(?:\s+(?:/d|-Path|-LiteralPath))?(?:\s+(?:\"[^\"]+\"|'[^']+'|[^\s|;&<>`$]+))?\s*$"
    r"|Test-Path\s+(?:-(?:Path|LiteralPath|PathType)\s+\S+\s*)*(?:\"[^\"]+\"|'[^']+'|[^\s|;&<>`$]+)\s*$"
    r"|git(?:\.exe)?(?:\s+-C\s+(?:\"[^\"]+\"|'[^']+'|[^\s|;&<>`$]+))?\s+(?:"
    r"rev-parse\s+(?:--short\s+)?(?:HEAD|--abbrev-ref\s+HEAD|--show-toplevel)"
    r"|branch(?:\s+(?:--show-current|-a|--all|-v|-vv|--list))?"
    r"|remote\s+-v"
    r"|status(?:\s+(?:-s|--short|-b|--branch|-sb|-bs|--porcelain(?:=v[12])?|-u(?:no|normal|all)?|--untracked-files(?:=(?:no|normal|all))?|--ignored|--|(?:\"[^\"]+\"|'[^']+'|[^\s|;&<>`$-][^\s|;&<>`$]*)))*"
    r")\s*$"
    r"|(?:python(?:\d+(?:\.\d+)?)?|py|node|npm|dotnet|git|rustc|cargo|go|cmake)(?:\.exe)?\s+(?:--version|-V)\s*$"
    r")",
    re.IGNORECASE,
)

_BOUNDED_CIM_HEAD_RE = re.compile(
    r"^\s*(?:Get-CimInstance|gcim)\b",
    re.IGNORECASE,
)
_BOUNDED_CIM_CLASS_RE = re.compile(
    r"\b(?:Win32_SerialPort|Win32_OperatingSystem|Win32_ComputerSystem|Win32_Processor|Win32_LogicalDisk|Win32_Battery|Win32_BIOS)\b",
    re.IGNORECASE,
)
_BOUNDED_CIM_FILTER_RE = re.compile(
    r"(?:^|\s)(?:-Filter|-Query)\s+",
    re.IGNORECASE,
)
_SAFE_PS_PIPE_STAGE_RE = re.compile(
    r"^\s*(?:Where-Object|where|\?|Select-Object|select|Format-Table|ft|Format-List|fl|Sort-Object|sort)\b",
    re.IGNORECASE,
)


def _split_unquoted_pipes(cmd: str) -> list[str] | None:
    """Split cmd on unquoted `|`, returning None if unsafe shell metacharacters are present."""
    parts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "`":
            return None
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif not in_single and not in_double:
            if ch in {">", "<", ";", "&"}:
                return None
            if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                return None
            if ch == "|":
                if i + 1 < n and cmd[i + 1] == "|":
                    return None
                parts.append("".join(buf).strip())
                buf = []
                i += 1
                continue
            buf.append(ch)
        else:
            buf.append(ch)
        i += 1
    if in_single or in_double:
        return None
    parts.append("".join(buf).strip())
    return parts


def _is_lightweight_cim_pipeline(cmd: str) -> bool:
    """Return True for bounded Get-CimInstance queries with optional safe PS filter/select pipes."""
    stages = _split_unquoted_pipes(cmd)
    if not stages or len(stages) > 4:
        return False
    head = stages[0]
    if not _BOUNDED_CIM_HEAD_RE.match(head):
        return False
    has_filter = bool(_BOUNDED_CIM_FILTER_RE.search(head))
    has_small_class = bool(_BOUNDED_CIM_CLASS_RE.search(head))
    has_where_stage = any(
        re.match(r"^\s*(?:Where-Object|where|\?)\b", st, re.IGNORECASE) for st in stages[1:]
    )
    if not (has_filter or has_small_class or has_where_stage):
        return False
    return all(bool(_SAFE_PS_PIPE_STAGE_RE.match(st)) for st in stages[1:])

_BOUNDED_GIT_LOG_RE = re.compile(
    r"^\s*git(?:\.exe)?\s+log\b",
    re.IGNORECASE,
)
_BOUNDED_GIT_LOG_LIMIT_RE = re.compile(
    r"(?:^|\s)(?:-n\s*([1-9]|[12]\d|30)|--max-count(?:=|\s+)([1-9]|[12]\d|30)|-([1-9]|[12]\d|30))(?:\s|$)"
)
_HEAVY_GIT_LOG_FLAG_RE = re.compile(
    r"(?:^|\s)(?:-p|--patch|--stat|--numstat|--shortstat|--raw|-S\b|-G\b|--all\b|--follow\b)",
    re.IGNORECASE,
)

_SHALLOW_LS_CMD_RE = re.compile(
    r"^\s*(?:Get-ChildItem|gci|Get-Item|gi|ls|dir)\b",
    re.IGNORECASE,
)
_RECURSIVE_LS_FLAG_RE = re.compile(
    r"(?:^|\s)(?:-Recurse\b|-Depth\b|-[a-zA-Z]*[rR][a-zA-Z]*\b|/s\b)",
    re.IGNORECASE,
)


def _has_unsafe_chain_meta(cmd: str) -> bool:
    """Return True if cmd contains pipes, redirections, subshells, backticks, or `||`."""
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
            if ch in {"|", ">", "<"}:
                return True
            if ch == "&" and not (i + 1 < n and cmd[i + 1] == "&") and not (i > 0 and cmd[i - 1] == "&"):
                return True
            if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                return True
        i += 1
    return False


def _is_lightweight_passthrough_statement(stmt: str) -> bool:
    """Return True if a single shell statement is inherently small and safe to pass through."""
    s = stmt.strip()
    if not s or _has_unquoted_shell_meta(s):
        return False
    if _LIGHTWEIGHT_PASSTHROUGH_CMD_RE.match(s):
        return True
    if _BOUNDED_GIT_LOG_RE.match(s):
        return bool(_BOUNDED_GIT_LOG_LIMIT_RE.search(s)) and not bool(_HEAVY_GIT_LOG_FLAG_RE.search(s))
    if _SHALLOW_LS_CMD_RE.match(s):
        return not bool(_RECURSIVE_LS_FLAG_RE.search(s))
    return False


def should_skip_command(cmd: str, args: dict[str, Any]) -> bool:
    """Return True if the command must not be wrapped by frostbyte."""
    if args.get("RunPersistent"):
        return True
    stripped = cmd.strip()
    if not stripped:
        return True
    if _SKIP_CMD_RE.match(stripped) or _INTERACTIVE_FLAG_RE.search(stripped):
        return True
    if not _has_unquoted_shell_meta(stripped) and _is_lightweight_passthrough_statement(stripped):
        return True
    if _is_lightweight_cim_pipeline(stripped):
        return True
    if not _has_unsafe_chain_meta(stripped):
        stmts = _split_shell_statements(stripped)
        if 1 <= len(stmts) <= 6 and all(_is_lightweight_passthrough_statement(s) for s in stmts):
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


def _fit_slice_end_to_bytes(
    path: Path,
    start_line: int,
    max_end_line: int,
    limit_bytes: int,
) -> int | None:
    """Return the largest 1-based end_line in [start_line, max_end_line] fitting within limit_bytes.

    Returns ``None`` if the file cannot be read or even ``start_line`` alone exceeds ``limit_bytes``.
    """
    try:
        if not path.is_file() or start_line < 1 or max_end_line < start_line or limit_bytes <= 0:
            return None
        total = 0
        last_ok: int | None = None
        with path.open("rb") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                if lineno < start_line:
                    continue
                if lineno > max_end_line:
                    break
                if total + len(raw_line) > limit_bytes:
                    break
                total += len(raw_line)
                last_ok = lineno
        return last_ok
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
        # shlex(non-POSIX) only groups quotes at the start of a token.
        # Separate PowerShell's named path prefix from its quoted argument.
        normalized = re.sub(r'''(?i)(?<!\S)(-literalpath|-path):(?=["'])''', r"\1 ", stripped)
        raw_tokens = shlex.split(normalized, posix=False)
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


def _clear_dirty_src_files(cfg: Config, sid: str) -> None:
    """Clear dirty-since-last-test source list once a test/verification command runs."""
    if not sid:
        return
    path = _session_guard_cache_path(cfg, sid)
    state = _load_session_guard(path)
    if state.get("dirty_src_files"):
        state["dirty_src_files"] = []
        state["last_test_ts"] = time.time()
        _save_session_guard(path, state)


def get_dirty_untested_files(cfg: Config, sid: str) -> list[str]:
    """Return source files edited since the last test command in this session."""
    if not sid:
        return []
    state = _load_session_guard(_session_guard_cache_path(cfg, sid))
    return [str(p) for p in (state.get("dirty_src_files") or []) if str(p).strip()]


_WEB_FETCH_CMD_NAMES = frozenset({
    "curl", "curl.exe", "wget", "wget.exe",
    "invoke-webrequest", "iwr", "invoke-restmethod", "irm",
})
_HTTP_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_LOCAL_HOST_RE = re.compile(
    r"^https?://(?:localhost|127(?:\.\d{1,3}){3}|0\.0\.0\.0|\[::1\]|::1|host\.docker\.internal|[^/:]+\.local)(?::\d+)?(?:/|$|\?)",
    re.IGNORECASE,
)
_WEB_FETCH_SAFE_PIPE_RE = re.compile(
    r"\|\s*(?:jq|python3?|py|head|tail|Select-Object|Select-String|rg|grep|findstr|ConvertFrom-Json|Measure-Object)\b",
    re.IGNORECASE,
)
_WEB_FETCH_WRITE_OR_HEAD_RE = re.compile(
    r"(?:(?:^|\s)(?:-o|--output|-O|--remote-name|-OutFile|-I|--head)(?:\s|$)|-Method\s+Head\b|-X\s+HEAD\b|(?:^|\s)>>?\s*\S)",
    re.IGNORECASE,
)


def _is_local_url(url: str) -> bool:
    return bool(_LOCAL_HOST_RE.match((url or "").strip()))


def _check_web_fetch_bypass(cfg: Config, cmd: str) -> dict[str, Any] | None:
    """Block raw external curl/wget/Invoke-WebRequest dumps in run_command; redirect to fb_fetch/fb_execute."""
    if not cfg.guard_urls or not cmd.strip():
        return None
    for stmt in _split_shell_statements(cmd):
        s = stmt.strip()
        if not s:
            continue
        if _WEB_FETCH_SAFE_PIPE_RE.search(s) or _WEB_FETCH_WRITE_OR_HEAD_RE.search(s):
            continue
        try:
            toks = shlex.split(s, posix=False)
        except ValueError:
            toks = s.split()
        if not toks:
            continue
        head = _strip_outer_quotes(toks[0]).lower()
        if head not in _WEB_FETCH_CMD_NAMES:
            continue
        urls = [u.rstrip("',;)") for u in _HTTP_URL_RE.findall(s)]
        external = [u for u in urls if not _is_local_url(u)]
        if not external:
            continue
        sample_url = external[0][:160]
        return {
            "decision": "deny",
            "reason": (
                f"Blocked raw external web fetch (`{head}` -> {sample_url}) in `run_command` "
                "(raw HTML/JSON floods context). Use `fb_fetch(url=..., query=...)` to index & search "
                "cleanly, or parse in `fb_execute`."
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
    if not raw_tool_name:
        return {}
    from .codex_strip import MCP_TOOL_DENIED, codex_tool_rule
    from .generation_shaper import load_shaping_config
    from .state_store import append_jsonl

    mitm_dir = config.data_dir / "mitm"
    disabled = set(load_shaping_config(mitm_dir)["disabled_prompt_components"])
    if codex_tool_rule(raw_tool_name, disabled):
        append_jsonl(mitm_dir / "strip_audit.jsonl", {"event": MCP_TOOL_DENIED, "surface": "codex_hook"})
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": MCP_TOOL_DENIED,
            }
        }

    tool_input = payload.get("tool_input")
    if config.bypass or not isinstance(tool_input, dict):
        return {}
    is_shell = raw_tool_name.lower() in _CODEX_SHELL_TOOL_NAMES
    if not (is_shell or raw_tool_name == "apply_patch" or raw_tool_name.startswith("mcp__frostbyte__")):
        return {}
    cmd_key = "command" if "command" in tool_input else ("cmd" if "cmd" in tool_input else "command")
    if is_shell:
        cmd_val = str(tool_input.get(cmd_key) or "")
        cwd_val = str(tool_input.get("workdir") or payload.get("cwd") or "")
        mapped_name = "run_command"
        mapped_args: dict[str, Any] = {"CommandLine": cmd_val}
        if cwd_val:
            mapped_args["Cwd"] = cwd_val
    elif raw_tool_name.startswith("mcp__frostbyte__"):
        mapped_name = "call_mcp_tool"
        mapped_args = {"ToolName": raw_tool_name.removeprefix("mcp__frostbyte__"), "Arguments": tool_input}
    else:
        mapped_name = raw_tool_name
        mapped_args = dict(tool_input)

    inner_payload: dict[str, Any] = {
        "hookEventName": "PreToolUse",
        "conversationId": str(payload.get("session_id") or ""),
        "cwd": cwd_val if is_shell else payload.get("cwd"),
        "toolCall": {"name": mapped_name, "args": mapped_args},
    }
    _codex_call_id = next(
        (
            str(payload.get(k) or "").strip()
            for k in ("tool_use_id", "toolUseId", "toolCallId", "call_id", "callId")
            if str(payload.get(k) or "").strip()
        ),
        "",
    )
    if _codex_call_id:
        inner_payload["toolUseId"] = _codex_call_id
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


_SELF_HOST_ARG_PATH_KEYS = (
    "path", "Path", "file_path", "filePath", "target_file", "targetFile",
    "Cwd", "cwd", "workdir", "workingDirectory", "directory", "root",
    "workspacePath", "workspace_path",
)
_SELF_HOST_WORKSPACE_KEYS = (
    "cwd", "workingDirectory", "working_directory", "workspacePath", "workspace_path",
)
_SELF_HOST_WORKSPACE_LIST_KEYS = (
    "workspacePaths", "workspace_paths", "workspaceRoots", "workspace_roots",
    "workspaceUris", "workspace_uris",
)


def _self_host_workspace_candidates(payload: dict[str, Any]) -> list[Path]:
    import urllib.parse

    bases: list[Path] = []
    explicit: list[Path] = []

    def _to_path(raw: Any, *, base: Path | None = None) -> Path | None:
        s = str(raw or "").strip()
        if not s:
            return None
        if s.startswith("file://"):
            try:
                parsed = urllib.parse.urlparse(s)
                s = urllib.parse.unquote(parsed.path)
                if os.name == "nt" and s.startswith("/") and len(s) > 2 and s[2] == ":":
                    s = s[1:]
            except ValueError:
                return None
        try:
            p = Path(s).expanduser()
        except (OSError, ValueError):
            return None
        if p.is_absolute():
            return p
        if base is not None:
            return base / p
        return None

    for key in _SELF_HOST_WORKSPACE_KEYS:
        p = _to_path(payload.get(key))
        if p is not None:
            bases.append(p)
            explicit.append(p)
    for key in _SELF_HOST_WORKSPACE_LIST_KEYS:
        vals = payload.get(key)
        if isinstance(vals, list):
            for v in vals:
                p = _to_path(v)
                if p is not None:
                    bases.append(p)
                    explicit.append(p)
    base = bases[0] if bases else None

    def _add_args(args: Any, depth: int = 0) -> None:
        if not isinstance(args, dict) or depth > 2:
            return
        for key in _SELF_HOST_ARG_PATH_KEYS:
            p = _to_path(args.get(key), base=base)
            if p is not None:
                explicit.append(p)
        edits = args.get("edits")
        if isinstance(edits, list):
            for e in edits[:64]:
                if isinstance(e, dict):
                    p = _to_path(e.get("path"), base=base)
                    if p is not None:
                        explicit.append(p)
        br = args.get("batch_replace")
        if isinstance(br, dict):
            p = _to_path(br.get("path"), base=base)
            if p is not None:
                explicit.append(p)
        for nested_key in ("Arguments", "arguments", "tool_input", "input"):
            nested = args.get(nested_key)
            if isinstance(nested, dict):
                _add_args(nested, depth + 1)

    tc = payload.get("toolCall")
    if isinstance(tc, dict):
        _add_args(tc.get("args"))
    for key in ("tool_input", "input", "args"):
        _add_args(payload.get(key))
    return explicit


def _self_host_bypass_for_payload(payload: dict[str, Any]) -> bool:
    try:
        from .edit_guards import is_self_host_workspace, self_host_bypass_enabled

        if not self_host_bypass_enabled():
            return False
        return any(is_self_host_workspace(p) for p in _self_host_workspace_candidates(payload))
    except Exception:
        return False


def _process_hook_payload_impl(
    payload: dict[str, Any],
    *,
    config: Config | None = None,
    runner_prefix: str | None = None,
) -> dict[str, Any]:
    """Evaluate a PreToolUse JSON payload and return a compliant hook decision."""
    cfg = config or Config.from_env()
    if _is_codex_hook_payload(payload):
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
    if tool_name:
        try:
            from . import headshot as _hs_usage
            from . import headshot_anti_reread as _hs_ar

            _ws_pre = _extract_workspace_cwd(payload)
            _is_self_host_pre = _self_host_bypass_for_payload(payload)
            _hs_usage.observe_headshot_tool_usage(
                sid=sid,
                tool_name=tool_name,
                args=args,
                workspace=_ws_pre,
                hook_phase="pre",
                data_dir=cfg.data_dir,
            )
            _pre_call_id = next(
                (
                    str(v).strip()
                    for v in (
                        payload.get("toolUseId"),
                        payload.get("tool_use_id"),
                        payload.get("toolCallId"),
                        payload.get("call_id"),
                        payload.get("callId"),
                        tool_call.get("id"),
                        tool_call.get("call_id"),
                        tool_call.get("toolUseId"),
                        tool_call.get("toolCallId"),
                    )
                    if str(v or "").strip()
                ),
                "",
            )
            _ar_res = _hs_ar.evaluate_pre_tool_anti_reread(
                sid=sid,
                tool_name=tool_name,
                args=args,
                workspace=_ws_pre,
                self_host=_is_self_host_pre,
                call_id=_pre_call_id,
                data_dir=cfg.data_dir,
            )
            if isinstance(_ar_res, dict):
                if _ar_res.get("action") == "deny":
                    return {
                        "decision": "deny",
                        "reason": str(_ar_res.get("reason") or "Duplicate read of active Head-Shot verbatim evidence."),
                    }
                if _ar_res.get("action") == "overwrite" and isinstance(_ar_res.get("overwrite"), dict):
                    return {
                        "decision": "allow",
                        "overwrite": dict(_ar_res["overwrite"]),
                        "reason": str(_ar_res.get("reason") or ""),
                    }
            _gate_res = _hs_usage.evaluate_headshot_compliance_gate(
                sid=sid,
                tool_name=tool_name,
                args=args,
                workspace=_ws_pre,
                self_host=_is_self_host_pre,
                data_dir=cfg.data_dir,
            )
            if isinstance(_gate_res, dict) and _gate_res.get("action") == "deny":
                return {
                    "decision": "deny",
                    "reason": str(_gate_res.get("reason") or "Verify high-confidence Head-Shot candidate first."),
                }
        except Exception:
            pass
    from .subagent_lock import check_subagent_lock_tamper, evaluate_subagent_lock

    subagent_decision = evaluate_subagent_lock(
        tool_name,
        args,
        payload=payload,
        sid=sid,
        data_dir=cfg.data_dir,
    )
    if subagent_decision is not None:
        return subagent_decision

    tamper_decision = check_subagent_lock_tamper(
        tool_name,
        args,
        sid=sid,
        data_dir=cfg.data_dir,
    )
    if tamper_decision is not None:
        return tamper_decision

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
        br_arg = args.get("batch_replace")
        is_dry_apply = bool(args.get("dry_run")) or (isinstance(br_arg, dict) and bool(br_arg.get("dry_run")))
        if not is_dry_apply:
            lock_decision = _check_collab_write_lock(_resolve_gate_sid(payload, sid, tool_name))
            if lock_decision is not None:
                return lock_decision
            edited_paths: list[str] = []
            for ed in (args.get("edits") or []):
                if isinstance(ed, dict) and ed.get("path"):
                    ep = str(ed["path"])
                    edited_paths.append(ep)
                    _invalidate_session_reads(cfg, sid, ep)
            if isinstance(br_arg, dict) and br_arg:
                _invalidate_all_session_reads(cfg, sid)
                if br_arg.get("path"):
                    edited_paths.append(str(br_arg["path"]))
            _record_session_edit_guard(cfg, sid, file_paths=edited_paths)
        return {"decision": "allow"}

    if is_mcp and tool_name == "fb_diagnose":
        _reset_discovery_streak(cfg, sid)
        cmd = str(args.get("command") or "")
        if sid and cmd and _looks_like_test_evidence_command(cmd):
            _clear_dirty_src_files(cfg, sid)
            try:
                from . import collab_blackboard

                collab_blackboard.record_test_evidence(
                    sid,
                    command=cmd[:180],
                    summary="invoked via fb_diagnose (exit status unverified)",
                )
            except Exception:
                pass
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
            _clear_dirty_src_files(cfg, sid)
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
            web_fetch_decision = _check_web_fetch_bypass(cfg, cmd)
            if web_fetch_decision is not None:
                return web_fetch_decision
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
        if should_skip_command(cmd, args):
            return {"decision": "allow"}
        prefix = resolve_runner_prefix(runner_prefix)
        b64 = encode_command_b64(cmd)
        use_cmd_file = os.name == "nt" and len(b64) > _WIN_HOOK_B64_MAX_CHARS
        cmd_arg = f"--b64 {b64}"
        if use_cmd_file:
            try:
                cmd_file = _write_hook_cmd_file(cfg.data_dir, cmd)
                cmd_arg = f'--cmd-file "{cmd_file}"'
            except OSError:
                cmd_arg = f"--b64 {b64}"
        if _is_bounded_shell_file_slice(cmd, cfg.guard_read_max_lines):
            return {
                "decision": "allow",
                "overwrite": {
                    "CommandLine": f"{prefix} bypass {cmd_arg}",
                },
            }
        sid_flag = f" --sid {sid}" if sid else ""
        return {
            "decision": "allow",
            "overwrite": {
                "CommandLine": f"{prefix} exec{sid_flag} {cmd_arg}",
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
                # Spill files are tool results, not an invitation to reload a full dump.
                # Bound the actual bytes even when a broad range passes the line guard.
                normalized_path = abs_path.replace("\\", "/").lower()
                is_tool_spill = "/.system_generated/steps/" in normalized_path and normalized_path.endswith("/output.txt")
                spill_offset = args.get("ByteOffset", args.get("byte_offset"))
                if is_tool_spill and tool_name in {"read_file", "view_file"} and not is_mcp and spill_offset is None:
                    spill_cap = min(cfg.guard_read_max_bytes, 7500)
                    spill_start = start_line if isinstance(start_line, int) and not isinstance(start_line, bool) and start_line >= 1 else 1
                    spill_end = end_line if isinstance(end_line, int) and not isinstance(end_line, bool) and end_line >= spill_start else spill_start + 79
                    requested_size = _slice_byte_size_up_to(file_path, spill_start, spill_end, spill_cap)
                    if requested_size is not None and requested_size > spill_cap:
                        fitted = _fit_slice_end_to_bytes(file_path, spill_start, spill_end, spill_cap)
                        if fitted is None:
                            return {"decision": "deny", "reason": "Tool output line exceeds evidence budget. Search for the needed evidence or use explicit ByteOffset pagination; do not infer omitted content."}
                        spill_overwrite = {"StartLine": spill_start, "EndLine": fitted}
                        turn_decision = _check_and_record_turn_read_budget(
                            cfg,
                            sid=sid,
                            tool_name=tool_name,
                            is_mcp=is_mcp,
                            file_path=file_path,
                            start_line=spill_start,
                            end_line=fitted,
                            step_idx=step_idx,
                            existing_overwrite=spill_overwrite,
                        )
                        if turn_decision is not None:
                            if turn_decision.get("decision") == "deny":
                                return turn_decision
                            if isinstance(turn_decision.get("overwrite"), dict):
                                spill_overwrite = turn_decision["overwrite"]
                                fitted = int(spill_overwrite.get("EndLine", fitted))
                        return {
                            "decision": "allow",
                            "overwrite": spill_overwrite,
                            "reason": f"PARTIAL tool output: limited to lines {spill_start}-{fitted}. Search or read needed lines starting at {fitted + 1}; do not infer omitted evidence.",
                        }
                if not bounded:
                    grace_lines = min(40, max(0, cfg.guard_read_max_lines // 5)) if suffix not in _DATA_LOG_SUFFIXES else 0
                    line_count = _count_file_lines_up_to(file_path, cfg.guard_read_max_lines + grace_lines)
                    byte_size = _file_byte_size(file_path)
                    within_grace = (
                        grace_lines > 0
                        and line_count is not None
                        and line_count <= cfg.guard_read_max_lines + grace_lines
                        and byte_size is not None
                        and byte_size <= cfg.guard_read_max_bytes
                    )
                    exceeds_lines = line_count is not None and line_count > cfg.guard_read_max_lines and not within_grace
                    exceeds_bytes = byte_size is not None and byte_size > cfg.guard_read_max_bytes
                    if exceeds_lines or exceeds_bytes:
                        if (
                            _effective_auto_slice_read(cfg)
                            and (exceeds_lines or exceeds_bytes)
                            and not is_mcp
                            and tool_name in {"read_file", "view_file"}
                            and suffix not in _DATA_LOG_SUFFIXES
                        ):
                            has_valid_start = (
                                isinstance(start_line, int)
                                and not isinstance(start_line, bool)
                                and start_line >= 1
                            )
                            slice_start_target = start_line if has_valid_start else 1
                            slice_end_target = slice_start_target + cfg.guard_read_max_lines - 1
                            slice_cap = min(cfg.guard_read_max_bytes * 2, max(cfg.guard_read_max_bytes, 16384))
                            fitted_end = _fit_slice_end_to_bytes(
                                file_path, slice_start_target, slice_end_target, slice_cap
                            )
                            if fitted_end is not None:
                                is_noop_overwrite = (
                                    slice_start_target == 1
                                    and line_count is not None
                                    and fitted_end >= line_count
                                )
                                overwrite_args: dict[str, Any] = (
                                    {"offset": slice_start_target, "limit": fitted_end - slice_start_target + 1}
                                    if tool_name == "sqz_read_file"
                                    else {"StartLine": slice_start_target, "EndLine": fitted_end}
                                )
                                eff_args = args if is_noop_overwrite else {**args, **overwrite_args}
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
                                turn_decision = _check_and_record_turn_read_budget(
                                    cfg,
                                    sid=sid,
                                    tool_name=tool_name,
                                    is_mcp=is_mcp,
                                    file_path=file_path,
                                    start_line=slice_start_target,
                                    end_line=fitted_end,
                                    step_idx=step_idx,
                                    existing_overwrite=None if is_noop_overwrite else overwrite_args,
                                )
                                if turn_decision is not None:
                                    return _reconcile_turn_budget_dedup(
                                        cfg,
                                        sid=sid,
                                        tool_name=tool_name,
                                        abs_path=abs_path,
                                        args=eff_args,
                                        step_idx=step_idx,
                                        turn_decision=turn_decision,
                                    )
                                _reset_discovery_streak(cfg, sid)
                                if is_noop_overwrite:
                                    return {"decision": "allow"}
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
                    byte_offset = args.get("ByteOffset") if args.get("ByteOffset") is not None else args.get("byte_offset")
                    has_byte_offset = (
                        isinstance(byte_offset, int)
                        and not isinstance(byte_offset, bool)
                        and byte_offset >= 0
                    )
                    if not has_byte_offset:
                        base_bounded_cap = cfg.guard_read_max_bytes * 2
                        req_lines = slice_end - slice_start + 1
                        # For small explicit line ranges under default config (>=16 KB),
                        # align with native read_file's 45 KB (46080 B) cap so short tool-output
                        # or JSON slices aren't blocked at 32 KB.
                        bounded_byte_cap = (
                            max(base_bounded_cap, 46080)
                            if (cfg.guard_read_max_bytes >= 16384 and req_lines <= 40)
                            else base_bounded_cap
                        )
                        byte_size = _file_byte_size(file_path)
                        if byte_size is not None and byte_size > bounded_byte_cap:
                            slice_bytes = _slice_byte_size_up_to(file_path, slice_start, slice_end, bounded_byte_cap)
                            if slice_bytes is not None and slice_bytes > bounded_byte_cap:
                                if (
                                    _effective_auto_slice_read(cfg)
                                    and not is_mcp
                                    and tool_name in {"read_file", "view_file"}
                                ):
                                    fitted_end = _fit_slice_end_to_bytes(
                                        file_path, slice_start, slice_end, bounded_byte_cap
                                    )
                                    if fitted_end is not None:
                                        is_noop_bounded = fitted_end >= slice_end
                                        overwrite_args = {"StartLine": slice_start, "EndLine": fitted_end}
                                        eff_args = args if is_noop_bounded else {**args, **overwrite_args}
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
                                        turn_decision = _check_and_record_turn_read_budget(
                                            cfg,
                                            sid=sid,
                                            tool_name=tool_name,
                                            is_mcp=is_mcp,
                                            file_path=file_path,
                                            start_line=slice_start,
                                            end_line=fitted_end,
                                            step_idx=step_idx,
                                            existing_overwrite=None if is_noop_bounded else overwrite_args,
                                        )
                                        if turn_decision is not None:
                                            return _reconcile_turn_budget_dedup(
                                                cfg,
                                                sid=sid,
                                                tool_name=tool_name,
                                                abs_path=abs_path,
                                                args=eff_args,
                                                step_idx=step_idx,
                                                turn_decision=turn_decision,
                                            )
                                        _reset_discovery_streak(cfg, sid)
                                        if is_noop_bounded:
                                            return {"decision": "allow"}
                                        return {
                                            "decision": "allow",
                                            "overwrite": overwrite_args,
                                        }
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
        if cfg.guard_reads and abs_path:
            turn_decision = _check_and_record_turn_read_budget(
                cfg,
                sid=sid,
                tool_name=tool_name,
                is_mcp=is_mcp,
                file_path=Path(abs_path),
                start_line=start_line if isinstance(start_line, int) and not isinstance(start_line, bool) else None,
                end_line=end_line if isinstance(end_line, int) and not isinstance(end_line, bool) else None,
                step_idx=step_idx,
            )
            if turn_decision is not None:
                return _reconcile_turn_budget_dedup(
                    cfg,
                    sid=sid,
                    tool_name=tool_name,
                    abs_path=abs_path,
                    args=args,
                    step_idx=step_idx,
                    turn_decision=turn_decision,
                )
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
        if tool_name == "apply_patch":
            paths = [
                str(Path(payload.get("cwd") or ".") / path)
                for path in re.findall(
                    r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$",
                    str(args.get("command") or "").replace("\r\n", "\n"),
                    re.MULTILINE,
                )
            ]
            for path in paths:
                _invalidate_session_reads(cfg, sid, path)
            _record_session_edit_guard(cfg, sid, file_paths=paths)
            return {"decision": "allow"}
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

    if (tool_name in _URL_TOOL_NAMES or tool_name.lower() in _URL_TOOL_NAMES) and cfg.guard_urls:
        url = str(args.get("Url") or args.get("url") or args.get("URL") or "").strip()
        if url and _is_local_url(url):
            return {"decision": "allow"}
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
                f"Use `fb_fetch(url=\"{url}\", query=...)` (or fetch clean markdown via `https://r.jina.ai/{url}` "
                "and query via `fb_index` + `fb_search`) instead of dumping raw HTML."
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
        "codebase-memory-mcp -> fb_map + fb_doc_drift (parallel)"
        if cfg.prefer_codebase_memory
        else "fb_map + fb_doc_drift (parallel)"
    )
    return (
        "[FrostByte Tool Policy] Orient/Learn: reuse snapshot + core docs (3 discovery calls, 2-3 key symbols; "
        "expand only for a concrete unanswered question). Stop at purpose/entry points/main flow/key modules; "
        "No tests/collection unless needed (new session is not a re-audit; correctness takes priority). "
        f"Audit/Review: {discover}; >200L: fb_read_slices(skeleton/outline); "
        "MEMORY: fb_read_slices(query=...); search: fb_batch_search. "
        "Edit: fb_read_slices(bundle=true), fb_impact, fb_apply_edits, fb_diagnose. "
        "Reuse helpers first; shortest complete diff (keep validation/security)."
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
        if _has_explicit_workspace_cwd(payload or {}):
            try:
                from . import cbm_index

                cbm_index.ensure_workspace_indexed(workspace, explicit=True)
            except Exception:
                pass
        resume_block = ""
        try:
            from .context_store import ContextStore

            _src_reason = str((payload or {}).get("source") or (payload or {}).get("reason") or "").strip().lower()
            _sess_id = _extract_conversation_id(payload)
            if _src_reason in {"compact", "resume"} or (_sess_id and _sess_id != "default"):
                _store = ContextStore(cfg.context_db_path)
                resume_block = _store.build_resume_state(
                    "" if _sess_id == "default" else _sess_id,
                    max_bytes=1600,
                )
        except Exception:
            resume_block = ""
        reminder = _build_session_tool_reminder(cfg)
        extra_tail = f"{resume_block}\n{reminder}" if resume_block else reminder
        extra_bytes = len(extra_tail.encode("utf-8")) + 1
        snapshot = session_snapshot(
            str(workspace),
            max_bytes=max(256, SNAPSHOT_BYTE_CAP - extra_bytes),
        )
        if not snapshot or not snapshot.strip():
            if not resume_block:
                return {}
            combined, _ = truncate_head_tail_utf8(extra_tail, max_bytes=SNAPSHOT_BYTE_CAP)
        else:
            combined, _ = truncate_head_tail_utf8(
                f"{snapshot}\n{extra_tail}",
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


_INTENT_TOOL_PATH_RE = re.compile(
    r"(?:https?://|[A-Za-z]:\\|/(?:src|tests|app|home|users|var|etc|tmp)/|\./[\w.-]+"
    r"|\b[\w.-]+\.(?:py|pyw|c|cc|cpp|cxx|h|hpp|ino|js|jsx|ts|tsx|mjs|cjs|html|css|scss|json|jsonl|yaml|yml|toml|md|txt|log|bin|elf|hex|csv|sql|sh|ps1|bat|cmd)\b"
    r"|`[^`]*(?:[/\\._():]|--)[^`]*`)",
    re.IGNORECASE,
)
_INTENT_TOOL_ACTION_RE = re.compile(
    r"\b(?:edit|ubah|ganti|modifikasi|perbaiki|fix|patch|hapus|delete|remove|rename|pindahkan|"
    r"buatkan?\s+file|tulis\s+file|baca|read|cek\s+file|lihat\s+file|inspect|cari\s+di|grep|search|"
    r"audit|refactor|implement|implementasi|kerjakan|tambahkan\s+ke|pasang|tutup\s+temuan|"
    r"run|jalankan|execute|test|pytest|unittest|build|compile|flash|upload|monitor|serial|com\d+|"
    r"esp32|stm32|mcu|board|firmware|hardware|git|commit|push|pull|diff|merge|rebase|branch|stash|"
    r"restart|server|proxy|mitm|dashboard|doctor|install|uninstall|pip|npm|npx|pnpm|yarn|cmake|"
    r"idf\.py|cargo|localhost|127\.0\.0\.1|"
    r"frostbyte|subagent|hook|hooks\.json|memory\.md|agents\.md|shaping_config|mcp|cdp|cookie|login)\b",
    re.IGNORECASE,
)
_INTENT_SHORT_CONT_RE = re.compile(
    r"^(?:lanjut|lanjutkan|continue|coba|cek|cek\s+lagi|ulangi|retry|sudah|oke|ok|ya|iya|sip|gas|"
    r"tidak|bukan|itu|tadi|barusan|kenapa\s+error|masih\s+error|gagal|belum\s+jalan)[!.?]*$",
    re.IGNORECASE,
)
_INTENT_QA_RE = re.compile(
    r"\b(?:apa\s+itu|apa\s+beda(?:nya)?|perbedaan|jelaskan|ceritakan|rangkum|ringkas|terjemahkan|translate|"
    r"artinya|bagaimana\s+(?:cara|prinsip|kerja)|mengapa|kenapa\s+(?:secara|bisa)|kapan\s+sebaiknya|"
    r"mana\s+yang\s+lebih|bandingkan|compare|explain|what\s+(?:is|are)|why\s+(?:does|do|is|are)|"
    r"how\s+(?:does|do|to)|difference\s+between|summarize|summarise|brainstorm|ide|konsep|teori|rumus|hitung|konversi)\b",
    re.IGNORECASE,
)
_INTENT_QA_STARTER_RE = re.compile(
    r"^(?:apa|siapa|kapan|dimana|di\s+mana|mengapa|kenapa|bagaimana|jelaskan|explain|what|why|how|who|when|where)\b",
    re.IGNORECASE,
)
_DIRECT_MAIN_IDE_RE = re.compile(
    r"\b(?:tanya|bertanya\s+(?:ke|pada)|untuk|ke)\s+(?:model\s+)?(?:main\s+ide|ide\s+model|executor)\b"
    r"|\bmodel\s+main\s+ide\b|\bask\s+(?:the\s+)?main\s+ide(?:\s+model)?\b",
    re.IGNORECASE,
)


def classify_prompt_intent(prompt: str) -> tuple[str, str]:
    """Classify user prompt into ('tools' | 'hybrid_pack' | 'auto' | 'skip', reason)."""
    text = (prompt or "").strip()
    if not text:
        return "skip", "empty"
    if _DIRECT_MAIN_IDE_RE.search(text) and not _INTENT_TOOL_ACTION_RE.search(text):
        return "skip", "direct_main_ide"
    if _INTENT_TOOL_PATH_RE.search(text):
        return "tools", "path_or_code"
    if _INTENT_TOOL_ACTION_RE.search(text):
        return "tools", "tool_keyword"
    if _INTENT_SHORT_CONT_RE.match(text):
        return "tools", "short_continuation"
    words = text.split()
    if len(words) <= 3 and "?" not in text and not _INTENT_QA_STARTER_RE.match(text):
        return "tools", "terse_followup"
    if _INTENT_QA_RE.search(text):
        return "hybrid_pack", "standalone_qa"
    return "auto", "ambiguous"


def _extract_user_request_text(content: str) -> str:
    """Extract prompt body from ``USER_EXPLICIT`` content (XML-wrapped or plain)."""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
    if m:
        return m.group(1).strip()
    if "<USER_REQUEST>" in content:
        idx = content.find("<USER_REQUEST>") + len("<USER_REQUEST>")
        tail = content[idx:]
        sys_idx = tail.find("<SYSTEM_MESSAGE>")
        if sys_idx >= 0:
            tail = tail[:sys_idx]
        return tail.strip()
    if "<SYSTEM_MESSAGE>" not in content:
        return content.strip()
    return ""


def _resolve_full_transcript_content(
    compact_path: Path,
    *,
    step_index: Any,
    created_at: str,
    content_prefix: str,
) -> str | None:
    """Look up the untruncated ``USER_EXPLICIT`` content from sibling ``transcript_full.jsonl``."""
    if compact_path.name == "transcript_full.jsonl":
        return None
    full_path = compact_path.with_name("transcript_full.jsonl")
    if not full_path.is_file():
        return None
    try:
        fsize = full_path.stat().st_size
        # Scan up to 1 MB from EOF first (covers the latest turn in <5ms); expand to 4 MB if needed.
        windows = [1048576] if fsize <= 1048576 else [1048576, min(fsize, 4194304)]
        for win in windows:
            if fsize > win:
                with full_path.open("rb") as fh:
                    fh.seek(-win, os.SEEK_END)
                    raw_text = fh.read().decode("utf-8", errors="replace")
                lines = raw_text.splitlines()[1:]
            else:
                lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
            for ln in reversed(lines[-400:]):
                try:
                    rec = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if str(rec.get("source") or "").strip().upper() != "USER_EXPLICIT":
                    continue
                full_content = rec.get("content")
                if not isinstance(full_content, str):
                    continue
                if step_index is not None and rec.get("step_index") == step_index:
                    return full_content
                if created_at and str(rec.get("created_at") or "") == created_at:
                    return full_content
                if content_prefix and full_content.startswith(content_prefix):
                    return full_content
    except OSError:
        return None
    return None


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
                trunc_fields = rec.get("truncated_fields")
                is_truncated = (
                    (isinstance(trunc_fields, list) and "content" in trunc_fields)
                    or ("<USER_REQUEST>" in content and "</USER_REQUEST>" not in content)
                )
                if is_truncated:
                    full_content = _resolve_full_transcript_content(
                        p,
                        step_index=rec.get("step_index"),
                        created_at=str(rec.get("created_at") or ""),
                        content_prefix=content[:200],
                    )
                    if full_content:
                        content = full_content
                extracted = _extract_user_request_text(content)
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


def _extract_recent_transcript_turns(
    transcript_path_raw: Any,
    *,
    current_user_step: str = "",
    current_prompt: str = "",
    max_turns: int = 4,
    history_query: str = "",
) -> list[dict[str, str]]:
    """Read bounded dialogue with provenance, optionally around an LLM-requested topic."""
    raw_path = str(transcript_path_raw or "").strip()
    if not raw_path:
        return []
    cap = max(2, min(16, int(max_turns or 4)))
    target_records = 1000 if history_query else (cap + 6)
    max_scan_bytes = 32 * 1024 * 1024
    chunk_size = 1024 * 1024
    records_rev: list[dict[str, Any]] = []
    try:
        p = Path(raw_path).expanduser()
        if not p.is_file():
            return []
        size = p.stat().st_size
        min_pos = max(0, size - max_scan_bytes)
        with p.open("rb") as stream:
            pos = size
            carry = b""
            while pos > min_pos and len(records_rev) < target_records:
                read_len = min(chunk_size, pos - min_pos)
                pos -= read_len
                stream.seek(pos)
                buf = stream.read(read_len) + carry
                parts = buf.splitlines()
                if pos > min_pos and parts:
                    carry = parts[0]
                    parts = parts[1:]
                else:
                    carry = b""
                for raw_line in reversed(parts):
                    if b"USER_EXPLICIT" not in raw_line and b"PLANNER_RESPONSE" not in raw_line:
                        continue
                    try:
                        record = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if not isinstance(record, dict) or not isinstance(record.get("content"), str) or not record["content"].strip():
                        continue
                    source = str(record.get("source") or "").upper()
                    if source == "USER_EXPLICIT":
                        req_txt = _extract_user_request_text(record["content"]).strip()
                        if re.match(r"^/(?:compact|clear)\b", req_txt, re.IGNORECASE):
                            continue
                        records_rev.append(record)
                    elif source == "MODEL" and str(record.get("type") or "").upper() == "PLANNER_RESPONSE":
                        records_rev.append(record)
                    if len(records_rev) >= target_records:
                        break
    except OSError:
        return []
    records = list(reversed(records_rev))

    current_norm = " ".join(str(current_prompt or "").split())
    current_step = str(current_user_step or "").strip()
    for index in range(len(records) - 1, -1, -1):
        record = records[index]
        if str(record.get("source") or "").upper() != "USER_EXPLICIT":
            continue
        request = _extract_user_request_text(record["content"])
        if (current_step and str(record.get("step_index") or "") == current_step) or (
            current_norm and " ".join(request.split()) == current_norm
        ):
            records = records[:index]
        break

    if history_query:
        query = str(history_query).strip().casefold()[:200]
        terms = re.findall(r"[\w-]{3,}", query)[:12]
        matches: list[tuple[int, int]] = []
        for index, record in enumerate(records):
            content = record["content"].casefold()
            ref = f"step:{record.get('step_index', '')}".casefold()
            score = 100 if query and (query == ref or query in content) else sum(t in content for t in terms)
            if score:
                matches.append((score, index))
        if not matches:
            return []
        _, anchor = max(matches)
        start = max(0, anchor - cap // 2)
        records = records[start:start + cap]
    else:
        records = records[-cap:]

    turns: list[dict[str, str]] = []
    for record in records:
        content = record["content"]
        truncated = record.get("truncated_fields")
        needs_full = isinstance(truncated, list) and "content" in truncated
        content_incomplete = False
        if needs_full or ("<USER_REQUEST>" in content and "</USER_REQUEST>" not in content):
            full = _resolve_full_transcript_content(
                p, step_index=record.get("step_index"),
                created_at=str(record.get("created_at") or ""), content_prefix=content[:200],
            )
            if full:
                content = full
            else:
                content_incomplete = True
                content += " [history truncated; full message unavailable]"
        role = "user" if str(record.get("source") or "").upper() == "USER_EXPLICIT" else "assistant"
        from . import headshot as _hs_turns
        text = _extract_user_request_text(content) if role == "user" else content
        text, _ = _hs_turns.smart_router.scrub_secrets(text)
        # Preserve full user and assistant dialogue verbatim (Rules §5: no artificial character truncation).
        text = "\n".join(ln.rstrip() for ln in text.replace("\r\n", "\n").splitlines()).strip()
        if not text or (turns and turns[-1]["role"] == role and turns[-1]["text"] == text):
            continue
        item: dict[str, Any] = {
            "role": role,
            "text": text,
            "ref": f"step:{record.get('step_index', '')}",
            "source": "transcript",
        }
        if content_incomplete:
            item["incomplete"] = True
        turns.append(item)
    return turns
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


def _bg_verifier_dispatch_enabled(*, mitm_dir: Path | None = None) -> bool:
    """Return True when background verifier/prespin dispatches are enabled.

    - Always enabled in explicit ``collaboration`` architecture mode.
    - Controlled by ``FROSTBYTE_BG_VERIFIER`` env var (``0``/``1``) or
      ``bg_verifier_enabled`` in ``mitm/shaping_config.json`` (default ``True``
      when unset so existing tests/setups remain backward-compatible; set
      ``bg_verifier_enabled: false`` in ``shaping_config.json`` to stop
      unprompted background verifier calls in pull-only mode).
    """
    from . import collab_blackboard

    if collab_blackboard.architecture_mode() == "collaboration":
        return True
    raw_env = os.environ.get("FROSTBYTE_BG_VERIFIER", "").strip().lower()
    if raw_env:
        return raw_env not in {"0", "false", "no", "off"}
    if mitm_dir is not None:
        shaping_path = Path(mitm_dir) / "shaping_config.json"
        if shaping_path.is_file():
            try:
                raw_cfg = json.loads(shaping_path.read_text(encoding="utf-8"))
                if isinstance(raw_cfg, dict) and isinstance(raw_cfg.get("bg_verifier_enabled"), bool):
                    return raw_cfg["bg_verifier_enabled"]
            except Exception:
                pass
    return True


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


def _append_auto_route_log(collab_dir: Any, entry: dict[str, Any]) -> None:
    """Append one routing decision to <collab_dir>/auto_route.jsonl (best-effort)."""
    try:
        from . import collab_blackboard

        base = Path(collab_dir) if collab_dir else collab_blackboard.resolve_collab_dir()
        base.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **entry}
        with (base / "auto_route.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


_EXTERNAL_STATE_PROMPT_RE = re.compile(
    r"(?i)\b(?:git|commit(?:ted)?|push(?:ed)?|pull(?:ed)?|rebase|merge|stash|branch|checkout|"
    r"status|diff|restart(?:ed)?|reboot|install(?:ed)?|reinstall|plugin|double\s*cek|cek\s+ulang|"
    r"working\s*tree|uncommitted)\b"
)


def _has_explicit_workspace_cwd(data: dict[str, Any]) -> bool:
    for key in ("cwd", "workingDirectory", "working_directory", "workspacePath", "workspace_path"):
        if str(data.get(key) or "").strip():
            return True
    for list_key in ("workspacePaths", "workspace_paths", "workspaceRoots", "workspace_roots", "workspaceUris", "workspace_uris"):
        vals = data.get(list_key)
        if isinstance(vals, list) and any(str(v or "").strip() for v in vals):
            return True
    return False


def _find_git_root_marker(ws_cwd: Path) -> bool:
    try:
        cur = ws_cwd.resolve()
    except OSError:
        return False
    for cand in (cur, *cur.parents):
        try:
            if (cand / ".git").exists():
                return True
        except OSError:
            return False
    return False


def _probe_live_git_state(
    ws_cwd: Path,
    *,
    explicit_cwd: bool = True,
    is_pytest: bool = False,
    timeout_sec: float = 0.45,
) -> dict[str, Any] | None:
    """Fast single-call live Git snapshot (`HEAD`, branch, ahead/behind, dirty/untracked); fail-open -> None."""
    env_flag = (os.environ.get("FROSTBYTE_HOOK_GIT_STATE") or "").strip().lower()
    if env_flag in ("0", "false", "no", "off"):
        return None
    if is_pytest and not explicit_cwd and env_flag not in ("1", "true", "yes", "on"):
        return None
    if not ws_cwd.is_dir() or not _find_git_root_marker(ws_cwd):
        return None
    try:
        import subprocess

        proc = subprocess.run(
            ["git", "status", "--porcelain=v2", "--branch"],
            cwd=str(ws_cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.15, float(timeout_sec)),
            check=False,
        )
        if proc.returncode != 0:
            return None
    except Exception:
        return None

    oid = ""
    branch = ""
    ab = ""
    dirty = 0
    untracked = 0
    for line in (proc.stdout or "").splitlines():
        if line.startswith("# branch.oid "):
            raw_oid = line[13:].strip()
            oid = "unborn" if raw_oid == "(initial)" else raw_oid[:7]
        elif line.startswith("# branch.head "):
            raw_head = line[14:].strip()
            branch = "detached" if raw_head == "(detached)" else raw_head
        elif line.startswith("# branch.ab "):
            parts = line[12:].strip().split()
            if len(parts) == 2:
                ab = f"{parts[0]}/{parts[1]}"
        elif line.startswith(("1 ", "2 ", "u ")):
            dirty += 1
        elif line.startswith("? "):
            untracked += 1
    if not oid and not branch:
        return None
    if dirty == 0 and untracked == 0:
        tree = "clean"
    else:
        bits = []
        if dirty:
            bits.append(f"{dirty}M")
        if untracked:
            bits.append(f"{untracked}?")
        tree = f"dirty({' '.join(bits)})"
    meta_bits = [b for b in (branch, ab, tree) if b]
    summary = f"{oid or 'unknown'} ({', '.join(meta_bits)})"
    return {
        "oid": oid,
        "branch": branch,
        "ab": ab,
        "dirty": dirty,
        "untracked": untracked,
        "tree": tree,
        "summary": summary,
        "sig": f"{oid}|{branch}|{ab}|{dirty}|{untracked}",
    }


def _build_live_git_state_notice(
    curr: dict[str, Any],
    prev: dict[str, Any] | None,
    *,
    prompt: str,
    rid: str,
) -> str:
    """Build strict zero-bloat live Git state notice only on external change or external-state prompt cues."""
    curr_sig = str(curr.get("sig") or "")
    curr_summary = str(curr.get("summary") or "")
    if not curr_sig or not curr_summary:
        return ""
    prev_sig = str(prev.get("sig") or "") if isinstance(prev, dict) else ""
    prev_summary = str(prev.get("summary") or "") if isinstance(prev, dict) else ""
    changed = bool(prev_sig and prev_sig != curr_sig)
    if changed:
        return (
            f"[FrostByte Live Git State | fb_sid={rid}] "
            f"LIVE NOW: {curr_summary} (changed since last turn: {prev_summary or prev_sig} -> {curr_summary}). "
            "STRICT RULE: Prior-turn git/working-tree status is STALE. NEVER claim uncommitted, committed, pushed, clean, or dirty state contradicting this live snapshot or from memory without running `git status`."
        )
    if _EXTERNAL_STATE_PROMPT_RE.search(prompt or ""):
        return (
            f"[FrostByte Live Git State | fb_sid={rid}] "
            f"LIVE NOW: {curr_summary}. "
            "STRICT RULE: Do NOT assert git/working-tree/commit/push/install state from earlier turns; use this live snapshot or run a fresh check."
        )
    return ""


def _attach_live_git_notice(resp: dict[str, Any], notice: str) -> dict[str, Any]:
    if not notice:
        return resp
    if isinstance(resp, dict):
        steps = resp.get("injectSteps")
        if isinstance(steps, list) and steps:
            first = steps[0]
            if isinstance(first, dict) and isinstance(first.get("systemMessage"), dict):
                existing = str(first["systemMessage"].get("systemMessage") or "")
                merged = f"{existing}\n\n{notice}" if existing else notice
                updated_steps = list(steps)
                updated_first = dict(first)
                updated_first["systemMessage"] = {**first["systemMessage"], "systemMessage": merged}
                updated_steps[0] = updated_first
                return {**resp, "injectSteps": updated_steps}
    return {"injectSteps": [{"systemMessage": {"systemMessage": notice}}]}

def _merge_with_headshot(resp: dict[str, Any], block: str) -> dict[str, Any]:
    """Attach a Head-Shot Target Pack block onto *resp* without ever discarding *resp*."""
    if not block:
        return resp
    if isinstance(resp, dict):
        steps = resp.get("injectSteps")
        if isinstance(steps, list) and steps:
            first = steps[0]
            if isinstance(first, dict) and isinstance(first.get("systemMessage"), dict):
                existing = str(first["systemMessage"].get("systemMessage") or "")
                if "[FrostByte Head-Shot Target Pack" in existing:
                    return resp
                merged = f"{existing}\n\n{block}" if existing else block
                updated_steps = list(steps)
                updated_first = dict(first)
                updated_first["systemMessage"] = {**first["systemMessage"], "systemMessage": merged}
                updated_steps[0] = updated_first
                return {**resp, "injectSteps": updated_steps}
    return {"injectSteps": [{"systemMessage": {"systemMessage": block}}]}


def _empty_headshot_telemetry(skipped_reason: str = "") -> dict[str, Any]:
    return {
        "headshot_hash": "",
        "headshot_targets": 0,
        "headshot_candidates": 0,
        "headshot_tests": 0,
        "headshot_bytes": 0,
        "headshot_ms": 0,
        "headshot_source": "none",
        "headshot_reused": False,
        "headshot_graph_expanded": False,
        "headshot_skipped_reason": skipped_reason,
        "headshot_inferred_mode": "",
        "headshot_inferred_margin": 0.0,
        "headshot_inferred_unknown_ratio": 0.0,
        "headshot_inferred_abstained": False,
        "headshot_tier2_status": "",
        "headshot_tier2_ms": 0.0,
        "headshot_tier2_accepted": 0,
        "headshot_tier2_rejected": 0,
    }


_NOISY_OUTCOME_TOOLS = frozenset(
    {
        "update_focus",
        "update_steps",
        "notify_user",
    }
)
_READ_SEARCH_TOOLS = frozenset(
    {
        "fb_read_slices",
        "fb_batch_search",
        "fb_search",
        "fb_map",
        "fb_refs",
        "fb_impact",
        "fb_doc_drift",
        "fb_stats",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "grep_search",
        "find_by_name",
        "list_dir",
        "get_code_snippet",
        "search_graph",
        "trace_path",
        "check_index_coverage",
        "get_file_outline",
        "get_architecture",
        "list_projects",
    }
)
_EXEC_TEST_TOOLS = frozenset(
    {
        "fb_diagnose",
        "fb_execute",
        "fb_batch",
        "run_command",
        "command_status",
        "fb_apply_edits",
        "fb_preflight_edits",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
    }
)
_EXIT_CODE_PREFIX_RE = re.compile(r"^\s*exit\s+(\d+)\b", re.IGNORECASE)
_PYTEST_FAIL_RE = re.compile(r"(?:^\s*FAILED[:\s]|\b(\d+)\s+failed\b|\b(\d+)\s+errors?\b)", re.IGNORECASE | re.MULTILINE)
_PYTEST_PASS_RE = re.compile(r"\b(\d+)\s+passed\b", re.IGNORECASE)
_TOOL_ERR_PREFIX_RE = re.compile(
    r"(?:^Encountered error in\b|^Edit validation failed\b|^PREFLIGHT NEEDS_FIX\b|^Tool execution failed\b|^Traceback \(most recent call last\):)",
    re.IGNORECASE | re.MULTILINE,
)


def _strip_antigravity_generic_header(content: str) -> str:
    """Strip standard Antigravity GENERIC timestamp prefix lines without touching body."""
    lines = str(content or "").splitlines()
    idx = 0
    while idx < len(lines) and (
        lines[idx].startswith("Created At:")
        or lines[idx].startswith("Completed At:")
        or not lines[idx].strip()
    ):
        idx += 1
    return "\n".join(lines[idx:]).strip()


def _extract_tool_target_hint(tool_name: str, args: dict[str, Any] | None) -> str:
    """Extract a compact, non-sensitive target hint from tool arguments."""
    if not isinstance(args, dict):
        return ""
    from . import smart_router

    for k in ("path", "file", "AbsolutePath", "TargetFile", "command", "CommandLine", "verify", "query", "symbol", "target", "intent", "summary"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            v_clean, _ = smart_router.scrub_secrets(v)
            return " ".join(v_clean.split())[:64]
    reqs = args.get("requests")
    if isinstance(reqs, list) and reqs:
        paths: list[str] = []
        for it in reqs[:3]:
            if isinstance(it, dict):
                p = str(it.get("path") or it.get("symbol") or "").strip()
                if p:
                    s_ln = it.get("start_line")
                    e_ln = it.get("end_line")
                    if s_ln and e_ln:
                        p = f"{p}:L{s_ln}-{e_ln}"
                    if p not in paths:
                        paths.append(p)
        if paths:
            sfx = f" +{len(reqs) - len(paths)}" if len(reqs) > len(paths) else ""
            return (", ".join(paths[:2]) + sfx)[:64]
    edits = args.get("edits")
    if isinstance(edits, list) and edits:
        epaths: list[str] = []
        for it in edits[:3]:
            if isinstance(it, dict):
                p = str(it.get("path") or "").strip()
                if p and p not in epaths:
                    epaths.append(p)
        if epaths:
            return ", ".join(epaths[:2])[:64]
    queries = args.get("queries")
    if isinstance(queries, list) and queries:
        q0 = queries[0]
        if isinstance(q0, str) and q0.strip():
            return " ".join(q0.split())[:64]
        if isinstance(q0, dict):
            pat = str(q0.get("pattern") or q0.get("query") or "").strip()
            if pat:
                return " ".join(pat.split())[:64]
    return ""


def _classify_tool_outcome(
    tool_name: str,
    *,
    rec: dict[str, Any] | None = None,
    content: str = "",
) -> str:
    """Classify observed tool outcome honestly (never assume success from event type alone)."""
    t_low = str(tool_name or "").strip().lower()
    r = rec if isinstance(rec, dict) else {}
    body = _strip_antigravity_generic_header(content)
    head_lines = "\n".join(body.splitlines()[:6])

    # 1. Explicit error / failure metadata on record
    if r.get("error") or r.get("is_error") is True or r.get("ok") is False:
        return "error"
    for ec_key in ("exit_code", "returncode", "exitCode"):
        ec_val = r.get(ec_key)
        if isinstance(ec_val, int) and not isinstance(ec_val, bool):
            return "ok(exit=0)" if ec_val == 0 else f"failed(exit={ec_val})"

    status_raw = str(r.get("status") or r.get("outcome") or "").strip()
    status_up = status_raw.upper()
    if status_up in ("ERROR", "FAILED", "FAIL", "TIMEOUT", "CANCELLED", "CANCELED", "ABORTED"):
        return status_raw.lower()

    # 2. Explicit tool-execution error prefixes in response body (any tool)
    if head_lines and _TOOL_ERR_PREFIX_RE.search(head_lines):
        return "error"

    is_read_tool = t_low in _READ_SEARCH_TOOLS
    is_exec_tool = t_low in _EXEC_TEST_TOOLS or not is_read_tool

    # 3. Command/test/edit result evidence in body (never scan raw read-file contents as test failures)
    if is_exec_tool and body:
        m_exit = _EXIT_CODE_PREFIX_RE.match(head_lines)
        if m_exit:
            code = int(m_exit.group(1))
            if code != 0:
                m_f = _PYTEST_FAIL_RE.search(body[:1200])
                if m_f and m_f.group(1):
                    return f"failed(exit={code}, {m_f.group(1)} failed)"
                return f"failed(exit={code})"
            m_f0 = _PYTEST_FAIL_RE.search(body[:1200])
            if m_f0:
                return "failed"
            m_p0 = _PYTEST_PASS_RE.search(body[:1200])
            if m_p0:
                return f"passed({m_p0.group(1)} passed)"
            return "ok(exit=0)"

        m_fail = _PYTEST_FAIL_RE.search(body[:1200])
        if m_fail:
            return "failed"
        m_pass = _PYTEST_PASS_RE.search(body[:1200])
        if m_pass:
            return f"passed({m_pass.group(1)} passed)"
        if "fb_apply_edits" in t_low and ("applied" in head_lines.lower() or "edited" in head_lines.lower()):
            return "applied"

    # 4. Explicit positive structured flags (only when body didn't show failure above)
    if status_up in ("PASSED", "PASS", "OK", "SUCCESS", "APPLIED"):
        return status_raw.lower()
    if r.get("ok") is True:
        return "ok"

    # 5. Read/search tools that finished cleanly (distinguish truncated/partial honestly)
    if is_read_tool and status_up in ("DONE", "COMPLETED"):
        if "[PARTIAL:" in body or "The output was large and was saved to:" in body:
            return "partial"
        return "completed"

    # 6. Never invent success from GENERIC/RESULT/DONE alone
    return "unknown"


def _extract_recent_tool_outcomes(
    transcript_path_raw: Any,
    *,
    max_items: int = 6,
) -> list[str]:
    """Extract bounded, scrubbed summaries of recent tool calls/results from transcript tail.

    Supports both real Antigravity compact transcript schema
    (``PLANNER_RESPONSE.tool_calls[]`` paired with subsequent ``GENERIC`` records)
    and flat ``TOOL_RESULT`` / ``TOOL_CALL`` records, distinguishing observed
    success, nonzero/error failure, pending, and unknown outcomes without
    defaulting presence of a response to success.
    """
    raw_path = str(transcript_path_raw or "").strip()
    if not raw_path:
        return []
    try:
        p = Path(raw_path).expanduser()
        if not p.is_file():
            return []
        fsize = p.stat().st_size
        win = 524288
        if fsize > win:
            with p.open("rb") as fh:
                fh.seek(-win, os.SEEK_END)
                raw_text = fh.read().decode("utf-8", errors="replace")
            lines = raw_text.splitlines()[1:]
        else:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    from . import smart_router

    limit = max(1, min(10, int(max_items or 6)))
    raw_entries: list[str] = []
    pending_calls: list[tuple[str, str]] = []

    def _emit_entry(tool_nm: str, hint: str, outcome: str) -> None:
        t_clean = str(tool_nm or "").strip()
        if not t_clean or t_clean.lower() in _NOISY_OUTCOME_TOOLS:
            return
        entry = f"{t_clean}({hint}) -> {outcome}" if hint else f"{t_clean} -> {outcome}"
        entry, _ = smart_router.scrub_secrets(entry)
        entry = " ".join(entry.split())[:140]
        if entry:
            raw_entries.append(entry)

    def _flush_pending(default_outcome: str) -> None:
        nonlocal pending_calls
        for t_nm, t_hint in pending_calls:
            _emit_entry(t_nm, t_hint, default_outcome)
        pending_calls = []

    for ln in lines[-400:]:
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        rtype = str(rec.get("type") or rec.get("event") or "").strip().upper()

        # Schema A: Antigravity compact transcript (PLANNER_RESPONSE.tool_calls[] + GENERIC)
        if rtype == "PLANNER_RESPONSE":
            if pending_calls:
                _flush_pending("unknown")
            tcs = rec.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    nm = str(tc.get("name") or "").strip()
                    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    if nm == "call_mcp_tool" and isinstance(args, dict):
                        raw_tn = str(args.get("ToolName") or "").strip()
                        if raw_tn.startswith('"') and raw_tn.endswith('"'):
                            try:
                                raw_tn = str(json.loads(raw_tn))
                            except Exception:
                                raw_tn = raw_tn.strip('"')
                        inner_nm = raw_tn.strip().strip('"').strip("'")
                        raw_ia = args.get("Arguments")
                        inner_args: dict[str, Any] = {}
                        if isinstance(raw_ia, dict):
                            inner_args = raw_ia
                        elif isinstance(raw_ia, str) and raw_ia.strip().startswith("{"):
                            try:
                                parsed_ia = json.loads(raw_ia)
                                if isinstance(parsed_ia, dict):
                                    inner_args = parsed_ia
                            except Exception:
                                inner_args = {}
                        if inner_nm:
                            nm = inner_nm
                            args = inner_args
                    if not nm:
                        continue
                    pending_calls.append((nm, _extract_tool_target_hint(nm, args)))
            continue

        if rtype == "GENERIC" and pending_calls:
            t_nm, t_hint = pending_calls.pop(0)
            outcome = _classify_tool_outcome(
                t_nm,
                rec=rec,
                content=str(rec.get("content") or ""),
            )
            _emit_entry(t_nm, t_hint, outcome)
            continue

        if rtype in ("USER_INPUT", "CHECKPOINT"):
            if pending_calls:
                _flush_pending("unknown")
            continue

        if rtype == "SYSTEM_MESSAGE":
            continue

        if rtype == "ERROR_MESSAGE":
            if pending_calls:
                _flush_pending("error")
            err_txt = " ".join(str(rec.get("error") or rec.get("content") or "").split())[:64]
            _emit_entry("runtime_error", err_txt, "error")
            continue

        # Schema B: Flat structured TOOL_RESULT / TOOL_CALL / COMMAND records
        tool_name = str(
            rec.get("tool_name")
            or rec.get("tool")
            or rec.get("name")
            or ""
        ).strip()
        if not tool_name and isinstance(rec.get("tool_call"), dict):
            tool_name = str(rec["tool_call"].get("name") or "").strip()
        if not tool_name and "TOOL" not in rtype and "COMMAND" not in rtype:
            continue
        if not tool_name:
            tool_name = rtype.lower()

        target_hint = _extract_tool_target_hint(tool_name, rec)
        if not target_hint and isinstance(rec.get("arguments"), dict):
            target_hint = _extract_tool_target_hint(tool_name, rec["arguments"])
        if not target_hint and isinstance(rec.get("args"), dict):
            target_hint = _extract_tool_target_hint(tool_name, rec["args"])

        body_str = str(rec.get("content") or rec.get("output") or rec.get("result") or "")
        if "CALL" in rtype and not body_str and not rec.get("status") and not rec.get("outcome") and "exit_code" not in rec:
            outcome = "pending"
        else:
            outcome = _classify_tool_outcome(tool_name, rec=rec, content=body_str)
        _emit_entry(tool_name, target_hint, outcome)

    if pending_calls:
        _flush_pending("pending")

    # Keep the most recent unique entries in chronological order
    deduped: list[str] = []
    seen: set[str] = set()
    for item in reversed(raw_entries):
        if item not in seen:
            seen.add(item)
            deduped.append(item)
        if len(deduped) >= limit:
            break
    deduped.reverse()
    return deduped

def _collect_headshot_session_context(
    *,
    ws_cwd: Path,
    prev_board: dict[str, Any],
    primary_goal_now: str,
    prev_primary: str,
    explicit_cwd: bool,
    ws_norm: str,
    rid: str = "",
    transcript_path: Any = None,
    current_user_step: str = "",
    current_prompt: str = "",
) -> tuple[dict[str, Any], str]:
    """Gather bounded, workspace-contained live git diff, recent turns, goals, blockers & tool outcomes for Head-Shot.

    NEVER reads ``last_headshot_pack`` for carry-over targets.
    """
    from . import headshot, smart_router

    def _clean_short(val: Any, limit: int = 240) -> str:
        s = " ".join(str(val or "").split()).strip()
        if not s:
            return ""
        s, _ = smart_router.scrub_secrets(s)
        return s[:limit]

    board = prev_board if isinstance(prev_board, dict) else {}
    prev_board_mods = [str(f) for f in (board.get("modified_files") or []) if str(f or "").strip()]

    git_act = (
        headshot.collect_workspace_git_activity(ws_cwd, extra_modified=prev_board_mods)
        if explicit_cwd and ws_cwd.is_dir()
        else {"modified_files": [], "diff_hunks": {}, "diff_sig": ""}
    )
    modified_files: list[str] = list(git_act.get("modified_files") or [])
    diff_hunks: dict[str, Any] = dict(git_act.get("diff_hunks") or {})
    diff_sig = str(git_act.get("diff_sig") or "")

    recent_turns = _extract_recent_transcript_turns(
        transcript_path,
        current_user_step=current_user_step,
        current_prompt=current_prompt,
        max_turns=8,
    )
    prior_goal = ""
    for g in (
        str(prev_primary or "").strip(),
        str(board.get("primary_goal") or "").strip(),
        str(board.get("goal_summary") or "").strip(),
    ):
        if g and not headshot._SLASH_COMMAND_RE.match(g):
            prior_goal = _clean_short(g, 300)
            break

    now_goal_raw = str(primary_goal_now or "").strip()
    now_goal = _clean_short(now_goal_raw, 300) if (now_goal_raw and not headshot._SLASH_COMMAND_RE.match(now_goal_raw)) else ""
    active_goal = now_goal or prior_goal
    distinct_prior_goal = prior_goal if (prior_goal and prior_goal != active_goal) else ""

    latest_user_decision = ""
    for d_raw in (
        board.get("latest_user_decision"),
        board.get("signoff_note"),
        board.get("debate_agreed_contract"),
    ):
        d_s = _clean_short(d_raw, 280)
        if d_s:
            latest_user_decision = d_s
            break

    open_blockers: list[str] = []
    raw_objs = board.get("plan_open_objections")
    if isinstance(raw_objs, list):
        for obj in raw_objs[:4]:
            if isinstance(obj, dict):
                txt = _clean_short(obj.get("reason") or obj.get("summary") or obj.get("note") or obj, 180)
            else:
                txt = _clean_short(obj, 180)
            if txt and txt not in open_blockers:
                open_blockers.append(txt)
    for b_raw in (
        board.get("plan_objection_note"),
        board.get("last_escalation_reason"),
    ):
        b_s = _clean_short(b_raw, 180)
        if b_s and b_s not in open_blockers:
            open_blockers.append(b_s)
    if board.get("pending_collab_job"):
        pj = _clean_short(board.get("pending_collab_job"), 120)
        if pj and f"pending_job:{pj}" not in open_blockers:
            open_blockers.append(f"pending_job:{pj}")
    # requires_post_review is internal routing state, not a newly discovered
    # user/task blocker. Keep its enforcement elsewhere; do not inject it as evidence.
    open_blockers = open_blockers[:4]

    recent_tool_outcomes = _extract_recent_tool_outcomes(transcript_path, max_items=5)
    last_test_sum = _clean_short(board.get("last_test_summary"), 140)
    if last_test_sum:
        lt_entry = f"tests: {last_test_sum}"
        if lt_entry not in recent_tool_outcomes:
            recent_tool_outcomes.append(lt_entry)
    recent_tool_outcomes = recent_tool_outcomes[:6]

    plan_summary = str(board.get("plan_summary") or board.get("current_plan") or "").strip()
    reviewer_status = _clean_short(board.get("reviewer_summary") or board.get("debate_status") or "", 220)
    context_updated_at = _clean_short(board.get("updated_at") or "", 40)

    ctx = {
        "sid": str(rid or "").strip(),
        "recent_turns": recent_turns,
        "history_reader": lambda query: _extract_recent_transcript_turns(
            transcript_path, current_user_step=current_user_step,
            current_prompt=current_prompt, max_turns=8, history_query=query,
        ),
        "active_goal": active_goal,
        "prior_goal": distinct_prior_goal,
        "latest_user_decision": latest_user_decision,
        "open_blockers": open_blockers,
        "recent_tool_outcomes": recent_tool_outcomes,
        "plan_summary": plan_summary,
        "reviewer_status": reviewer_status,
        "context_updated_at": context_updated_at,
        "modified_files": modified_files,
        "diff_hunks": diff_hunks,
        "diff_sig": diff_sig,
    }
    return ctx, diff_sig
def _code_modified_files_sig(ws_cwd: Path, modified_files: Any) -> str:
    """Fingerprint ONLY modified code files (path, size, mtime_ns) so non-code .md edits cannot trigger mid-task refresh."""
    from . import headshot as _hs_sig

    if not isinstance(modified_files, (list, tuple, set)):
        return "__clean__"
    code_rels = sorted(
        {
            str(f).replace("\\", "/").lstrip("./")
            for f in modified_files
            if str(f or "").strip() and _hs_sig._is_code_file_rel(str(f))
        }
    )
    if not code_rels:
        return "__clean__"
    parts: list[str] = []
    for rel in code_rels:
        try:
            st = (ws_cwd / rel).stat()
            parts.append(f"{rel.lower()}:{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            parts.append(f"{rel.lower()}:missing")
    return hashlib.sha256("|".join(parts).encode("utf-8", errors="replace")).hexdigest()[:16]


def _compute_mid_refresh_trigger(
    board: dict[str, Any],
    sctx: dict[str, Any],
    *,
    cur_diff_sig: str,
    ws_cwd: Path,
    turn_key: str,
) -> dict[str, Any]:
    """Compute a deterministic fingerprint of genuinely NEW mid-task evidence.

    Deduplicates repeated identical states without using latency as a veto over new failures,
    new blockers, or newly uncovered/stale edits.
    """
    from . import headshot as _hs_mid

    prev_mid_step = str(board.get("headshot_mid_refresh_step") or "").strip()
    same_turn = bool(turn_key and prev_mid_step == turn_key)
    seen_fps = (
        [str(x) for x in (board.get("headshot_mid_seen_fps") or []) if str(x or "").strip()]
        if same_turn
        else []
    )
    handled_fails = {
        " ".join(str(x).split()).lower()
        for x in (board.get("headshot_last_tool_outcomes") or [])
        if str(x or "").strip()
    }
    if same_turn:
        handled_fails.update(
            " ".join(str(x).split()).lower()
            for x in (board.get("headshot_mid_handled_fails") or [])
            if str(x or "").strip()
        )
    handled_blockers = {
        " ".join(str(x).split()).lower()
        for x in (board.get("headshot_last_blockers") or [])
        if str(x or "").strip()
    }
    if same_turn:
        handled_blockers.update(
            " ".join(str(x).split()).lower()
            for x in (board.get("headshot_mid_handled_blockers") or [])
            if str(x or "").strip()
        )
    handled_diffs = set()
    prev_diff = str(board.get("headshot_last_diff_sig") or "").strip()
    if prev_diff:
        handled_diffs.add(prev_diff)
    if same_turn:
        handled_diffs.update(
            str(x).strip()
            for x in (board.get("headshot_mid_handled_diffs") or [])
            if str(x or "").strip()
        )

    prev_hs = board.get("last_headshot_pack") if isinstance(board.get("last_headshot_pack"), dict) else {}
    prev_target_paths = {
        str(t.get("path") or "").replace("\\", "/").lstrip("./").lower()
        for t in (prev_hs.get("targets") or [])
        if isinstance(t, dict)
    }
    cur_mod_paths = sorted(
        {
            str(f).replace("\\", "/").lstrip("./").lower()
            for f in (sctx.get("modified_files") or [])
            if str(f or "").strip() and _hs_mid._is_code_file_rel(str(f))
        }
    )
    uncovered_mods = [p for p in cur_mod_paths if p not in prev_target_paths]
    prev_hs_stale = bool(prev_hs) and not _hs_mid.validate_cached_headshot_pack(prev_hs, ws_cwd)
    cur_diff_norm = cur_diff_sig or "__clean__"
    _self_edit_prefixes = (
        "fb_apply_edits",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
        "apply_patch",
    )
    has_new_self_edit_ok = any(
        (
            " ".join(str(x).split()).lower() not in handled_fails
            and re.split(r"[\s(:]", " ".join(str(x).split()).lower(), maxsplit=1)[0].strip() in _self_edit_prefixes
            and not _hs_mid._is_tool_outcome_failure(str(x))
        )
        for x in (sctx.get("recent_tool_outcomes") or [])
        if str(x or "").strip()
    )
    cur_code_mods_sig = _code_modified_files_sig(ws_cwd, sctx.get("modified_files") or [])
    prev_code_mods_sig = str(board.get("headshot_last_code_mods_sig") or "").strip()
    code_files_actually_changed = (not prev_code_mods_sig) or (cur_code_mods_sig != prev_code_mods_sig)
    # Editing files already targeted by the active Head-Shot pack via the assistant's own edit tool
    # is normal task execution, not uncovered scope expansion; also ignore non-code (.md) diff churn
    # when no code file actually changed since Turn 0.
    diff_triggered = bool(
        prev_diff
        and cur_diff_sig
        and cur_diff_norm not in handled_diffs
        and code_files_actually_changed
        and (bool(uncovered_mods) or (prev_hs_stale and not has_new_self_edit_ok))
    )

    new_tool_fails = sorted(
        {
            " ".join(str(x).split()).lower()
            for x in (sctx.get("recent_tool_outcomes") or [])
            if str(x or "").strip()
            and " ".join(str(x).split()).lower() not in handled_fails
            and _hs_mid._is_actionable_mid_refresh_failure(str(x))
        }
    )
    new_blockers = sorted(
        {
            " ".join(str(x).split()).lower()
            for x in (sctx.get("open_blockers") or [])
            if str(x or "").strip()
            and " ".join(str(x).split()).lower() not in handled_blockers
        }
    )

    has_new_signal = bool(diff_triggered or new_tool_fails or new_blockers)
    fp_payload = json.dumps(
        {
            "diff": cur_diff_norm if diff_triggered else "",
            "uncovered": uncovered_mods if diff_triggered else [],
            "stale": bool(prev_hs_stale and not has_new_self_edit_ok) if diff_triggered else False,
            "fails": new_tool_fails,
            "blockers": new_blockers,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    trigger_fp = hashlib.sha256(fp_payload.encode("utf-8", errors="replace")).hexdigest()[:16] if has_new_signal else ""
    already_seen = bool(trigger_fp and trigger_fp in seen_fps)
    # Safety ceiling against mid-task refresh latency churn within a single user turn (never latency-gated;
    # resets automatically on any new user prompt/turn).
    runaway_capped = len(seen_fps) >= 2
    should_run = bool(has_new_signal and not already_seen and not runaway_capped)
    return {
        "should_run": should_run,
        "trigger_fp": trigger_fp,
        "diff_sig": cur_diff_norm if diff_triggered else "",
        "new_tool_fails": new_tool_fails,
        "new_blockers": new_blockers,
        "seen_fps_count": len(seen_fps),
    }


def _build_mid_refresh_state_patch(
    prev_board: dict[str, Any] | None,
    *,
    turn_key: str,
    trigger_fp: str,
    trigger_fails: list[str] | None,
    trigger_blockers: list[str] | None,
    trigger_diff: str,
) -> dict[str, Any]:
    """Record handled mid-task trigger fingerprint/evidence for this user turn without blocking new evidence."""
    if not turn_key:
        return {}
    pb = prev_board if isinstance(prev_board, dict) else {}
    same_turn = str(pb.get("headshot_mid_refresh_step") or "").strip() == turn_key
    seen_fps = list(pb.get("headshot_mid_seen_fps") or []) if same_turn else []
    handled_fails = list(pb.get("headshot_mid_handled_fails") or []) if same_turn else []
    handled_blockers = list(pb.get("headshot_mid_handled_blockers") or []) if same_turn else []
    handled_diffs = list(pb.get("headshot_mid_handled_diffs") or []) if same_turn else []

    if trigger_fp and trigger_fp not in seen_fps:
        seen_fps.append(trigger_fp)
    for item in (trigger_fails or []):
        norm = " ".join(str(item).split()).lower()
        if norm and norm not in handled_fails:
            handled_fails.append(norm)
    for item in (trigger_blockers or []):
        norm = " ".join(str(item).split()).lower()
        if norm and norm not in handled_blockers:
            handled_blockers.append(norm)
    if trigger_diff and trigger_diff not in handled_diffs:
        handled_diffs.append(trigger_diff)

    return {
        "headshot_mid_refresh_step": turn_key,
        "headshot_mid_seen_fps": seen_fps[-24:],
        "headshot_mid_handled_fails": handled_fails[-24:],
        "headshot_mid_handled_blockers": handled_blockers[-16:],
        "headshot_mid_handled_diffs": handled_diffs[-16:],
    }


def _resolve_pre_invocation_headshot(
    *,
    prompt: str,
    ws_cwd: Path,
    rid: str,
    cdir: Any,
    prev_board: dict[str, Any],
    is_followup_msg: bool,
    primary_goal_now: str,
    prev_primary: str,
    user_step: str,
    explicit_cwd: bool,
    is_pytest: bool,
    mid_task_refresh: bool = False,
    mitm_dir: Path | None = None,
    invocation_num: int | None = None,
    data_dir: Path | str | None = None,
    transcript_path: Any = None,
    defer_commit_out: dict[str, Any] | None = None,
    mid_trigger_fp: str = "",
    mid_trigger_fails: list[str] | None = None,
    mid_trigger_blockers: list[str] | None = None,
    mid_trigger_diff: str = "",
) -> tuple[str, dict[str, Any], str]:
    """Compute Head-Shot Target Pack (3-step: Deterministic Fast Path -> LLM Router -> Strict Verify).

    NEVER carries over stale ``last_headshot_pack`` targets across prompts.
    Returns ``(rendered_block, telemetry_fields, pack_hash)``.
    """
    _ev_type = "mid_task_refresh" if mid_task_refresh else "pre_invocation"

    def _emit_hs_event(
        *,
        injected: bool,
        reused: bool = False,
        pack_hash_val: str = "",
        source_val: str = "none",
        latency_val: float = 0.0,
        pack_bytes_val: int = 0,
        targets_val: Any = None,
        candidates_val: Any = None,
        tests_val: Any = None,
        graph_expanded_val: bool = False,
        inf_t_val: dict[str, Any] | None = None,
        skipped_reason_val: str = "",
        rendered_val: str = "",
        verbatim_slice_count_val: int = 0,
        verbatim_bytes_val: int = 0,
        credited_slices_count_val: int = 0,
        credited_slices_val: Any = None,
        gate_reason_off_val: str = "",
        note_val: str = "",
    ) -> None:
        if not prompt:
            return
        if is_pytest and data_dir is None and not os.environ.get("FROSTBYTE_DATA_DIR"):
            return
        try:
            from . import headshot as _hs_log

            it = inf_t_val if isinstance(inf_t_val, dict) else {}
            _hs_log.append_headshot_event(
                prompt=prompt,
                workspace=ws_cwd,
                sid=rid,
                invocation_num=invocation_num,
                event_type=_ev_type,
                injected=injected,
                reused=reused,
                pack_hash=pack_hash_val,
                source=source_val,
                latency_ms=latency_val,
                pack_bytes=pack_bytes_val,
                targets=targets_val,
                candidates=candidates_val,
                tests=tests_val,
                graph_expanded=graph_expanded_val,
                inferred_mode=str(it.get("mode") or ""),
                margin=it.get("margin") if it.get("mode") else None,
                unknown_ratio=it.get("unknown_token_ratio") if it.get("mode") else None,
                abstained=bool(it.get("abstained")),
                abstain_reason=str(it.get("abstain_reason") or ""),
                skipped_reason=skipped_reason_val,
                note=note_val,
                action=str(it.get("tier2_action") or ("read" if injected else "skip")),
                reason=str(it.get("tier2_reason") or skipped_reason_val or ""),
                provider=str(it.get("tier2_provider") or ""),
                model=str(it.get("tier2_model") or ""),
                fallback_reason=str(it.get("tier2_fallback_reason") or ""),
                prompt_hash=_hs_log.normalize_prompt_hash(prompt),
                tier2={
                    "attempted": bool(it.get("tier2_attempted") or it.get("tier2_status")),
                    "trigger": str(it.get("tier2_trigger") or ""),
                    "status": str(it.get("tier2_status") or ""),
                    "action": str(it.get("tier2_action") or ("read" if injected else "skip")),
                    "reason": str(it.get("tier2_reason") or skipped_reason_val or ""),
                    "provider": str(it.get("tier2_provider") or ""),
                    "model": str(it.get("tier2_model") or ""),
                    "fallback_reason": str(it.get("tier2_fallback_reason") or ""),
                    "ms": float(it.get("tier2_ms") or 0.0),
                    "accepted": int(it.get("tier2_accepted") or 0),
                    "rejected": int(it.get("tier2_rejected") or 0),
                    "timeout_extended": bool(it.get("tier2_timeout_extended")),
                    "connect_phase": str(it.get("tier2_connect_phase") or ""),
                    "search_queries": list(it.get("tier2_search_queries") or [])[:3],
                    "cache_hit": str(it.get("tier2_status") or "").lower()
                    in ("cache_hit", "cache_hit_skip", "cache_hit_search", "cache_hit_search_resolved"),
                    "resolver_session_id": str(it.get("resolver_session_id") or ""),
                    "resolver_session_turns": int(it.get("resolver_session_turns") or 0),
                    "resolver_prompt_tokens": int(it.get("resolver_prompt_tokens") or 0),
                    "resolver_cached_tokens": int(it.get("resolver_cached_tokens") or 0),
                    "resolver_cache_hit": bool(it.get("resolver_cache_hit")),
                    "manifest_mode": str(it.get("tier2_manifest_mode") or ""),
                    "manifest_chars": int(it.get("tier2_manifest_chars") or 0),
                    "followup_hops": int(it.get("preread_followup_hops") or 0),
                    "payload_telemetry": (
                        dict(it["payload_telemetry"])
                        if isinstance(it.get("payload_telemetry"), dict)
                        else {}
                    ),
                },
                rendered=rendered_val,
                verbatim_slice_count=verbatim_slice_count_val,
                verbatim_bytes=verbatim_bytes_val,
                credited_slices_count=credited_slices_count_val,
                credited_slices=credited_slices_val,
                gate_reason_off=gate_reason_off_val,
                data_dir=data_dir,
            )
        except Exception:
            pass

    try:
        from . import cbm_bridge, collab_blackboard, headshot

        if not headshot.headshot_enabled():
            if not mid_task_refresh:
                if rid:
                    headshot.disarm_headshot_compliance_gate(sid=rid, reason="disabled", data_dir=data_dir)
                _emit_hs_event(injected=False, skipped_reason_val="disabled")
            return "", _empty_headshot_telemetry("disabled"), ""
        if not explicit_cwd:
            _emit_hs_event(injected=False, skipped_reason_val="implicit_cwd")
            return "", _empty_headshot_telemetry("implicit_cwd"), ""
        if not prompt or not ws_cwd.is_dir():
            _emit_hs_event(injected=False, skipped_reason_val="empty_prompt_or_cwd")
            return "", _empty_headshot_telemetry("empty_prompt_or_cwd"), ""
        ws_norm = cbm_bridge._norm_path_key(ws_cwd)
        prompt_hash = headshot.normalize_prompt_hash(prompt)
        if rid and not mid_task_refresh:
            try:
                from . import headshot_anti_reread as _hs_ar_pre

                _hs_ar_pre.set_session_reread_intent(
                    sid=rid,
                    prompt=prompt,
                    prompt_hash=prompt_hash,
                    workspace=ws_cwd,
                    data_dir=data_dir,
                )
            except Exception:
                pass
        prev_inj_step = str(prev_board.get("headshot_injected_step") or "") if isinstance(prev_board, dict) else ""
        prev_inj_hash = str(prev_board.get("headshot_injected_hash") or "") if isinstance(prev_board, dict) else ""
        prev_inj_prompt = str(prev_board.get("headshot_injected_prompt_hash") or "") if isinstance(prev_board, dict) else ""

        session_ctx, cur_diff_sig = _collect_headshot_session_context(
            ws_cwd=ws_cwd,
            prev_board=prev_board if isinstance(prev_board, dict) else {},
            primary_goal_now=primary_goal_now,
            prev_primary=prev_primary,
            explicit_cwd=explicit_cwd,
            ws_norm=ws_norm,
            rid=rid,
            transcript_path=transcript_path,
            current_user_step=user_step,
            current_prompt=prompt,
        )
        cur_code_mods_sig = _code_modified_files_sig(
            ws_cwd,
            session_ctx.get("modified_files") if isinstance(session_ctx, dict) else [],
        )

        prev_hs_for_build = (
            prev_board.get("last_headshot_pack")
            if (mid_task_refresh and isinstance(prev_board, dict) and isinstance(prev_board.get("last_headshot_pack"), dict))
            else None
        )
        pack_obj = headshot.build_headshot_pack(
            prompt,
            ws_cwd,
            sid=rid,
            explicit_workspace=explicit_cwd,
            auto_index_cbm=explicit_cwd,
            session_context=session_ctx,
            deadline_ms=headshot._DEFAULT_DEADLINE_MS,
            mitm_dir=mitm_dir,
            tier2_cache_dir=data_dir,
            prev_pack_record=prev_hs_for_build,
        )
        inf_t = pack_obj.inferred_telemetry if isinstance(pack_obj.inferred_telemetry, dict) else {}
        if not pack_obj.has_content:
            skip_rsn = pack_obj.skipped_reason or "no_verified_targets"
            telem = _empty_headshot_telemetry(skip_rsn)
            telem["headshot_ms"] = pack_obj.latency_ms
            telem["headshot_inferred_mode"] = str(inf_t.get("mode") or "")
            telem["headshot_inferred_margin"] = float(inf_t.get("margin") or 0.0)
            telem["headshot_inferred_unknown_ratio"] = float(inf_t.get("unknown_token_ratio") or 0.0)
            telem["headshot_inferred_abstained"] = bool(inf_t.get("abstained"))
            telem["headshot_tier2_status"] = str(inf_t.get("tier2_status") or "")
            telem["headshot_tier2_ms"] = float(inf_t.get("tier2_ms") or 0.0)
            telem["headshot_tier2_accepted"] = int(inf_t.get("tier2_accepted") or 0)
            telem["headshot_tier2_rejected"] = int(inf_t.get("tier2_rejected") or 0)
            telem["headshot_action"] = str(inf_t.get("tier2_action") or "skip")
            telem["headshot_provider"] = str(inf_t.get("tier2_provider") or "")
            telem["headshot_model"] = str(inf_t.get("tier2_model") or "")
            telem["headshot_fallback_reason"] = str(inf_t.get("tier2_fallback_reason") or "")
            _emit_hs_event(
                injected=False,
                source_val=pack_obj.source,
                latency_val=pack_obj.latency_ms,
                inf_t_val=inf_t,
                skipped_reason_val=skip_rsn,
            )
            if rid and not mid_task_refresh:
                headshot.disarm_headshot_compliance_gate(sid=rid, reason=f"skip:{skip_rsn}", data_dir=data_dir)
            if rid:
                try:
                    _skip_tools = list(session_ctx.get("recent_tool_outcomes") or []) if isinstance(session_ctx, dict) else []
                    _skip_blks = list(session_ctx.get("open_blockers") or []) if isinstance(session_ctx, dict) else []
                    skip_upd: dict[str, Any] = {
                        "headshot_last_diff_sig": cur_diff_sig or "__clean__",
                        "headshot_last_code_mods_sig": cur_code_mods_sig,
                    }
                    if mid_task_refresh:
                        skip_upd["headshot_last_tool_outcomes"] = _skip_tools[:12]
                        skip_upd["headshot_last_blockers"] = _skip_blks[:6]
                        _mid_tk = str(
                            user_step
                            or (prev_board.get("headshot_injected_step") if isinstance(prev_board, dict) else "")
                            or (prev_board.get("last_user_step") if isinstance(prev_board, dict) else "")
                            or (prev_board.get("headshot_injected_prompt_hash") if isinstance(prev_board, dict) else "")
                            or headshot.normalize_prompt_hash(prompt)
                        ).strip()
                        skip_upd.update(
                            _build_mid_refresh_state_patch(
                                prev_board,
                                turn_key=_mid_tk,
                                trigger_fp=mid_trigger_fp,
                                trigger_fails=mid_trigger_fails,
                                trigger_blockers=mid_trigger_blockers,
                                trigger_diff=mid_trigger_diff,
                            )
                        )
                    collab_blackboard.update_blackboard(rid, skip_upd, base_dir=cdir)
                except Exception:
                    pass
            return "", telem, ""

        rendered = pack_obj.rendered
        pack_hash = pack_obj.pack_hash
        telem = {
            "headshot_hash": pack_hash,
            "headshot_targets": len(pack_obj.targets),
            "headshot_candidates": len(pack_obj.candidates),
            "headshot_tests": len(pack_obj.tests),
            "headshot_bytes": len(rendered.encode("utf-8", errors="replace")),
            "headshot_ms": pack_obj.latency_ms,
            "headshot_source": pack_obj.source,
            "headshot_reused": False,
            "headshot_graph_expanded": pack_obj.graph_expanded,
            "headshot_skipped_reason": "",
            "headshot_inferred_mode": str(inf_t.get("mode") or ""),
            "headshot_inferred_margin": float(inf_t.get("margin") or 0.0),
            "headshot_inferred_unknown_ratio": float(inf_t.get("unknown_token_ratio") or 0.0),
            "headshot_inferred_abstained": bool(inf_t.get("abstained")),
            "headshot_tier2_status": str(inf_t.get("tier2_status") or ""),
            "headshot_tier2_ms": float(inf_t.get("tier2_ms") or 0.0),
            "headshot_tier2_accepted": int(inf_t.get("tier2_accepted") or 0),
            "headshot_tier2_rejected": int(inf_t.get("tier2_rejected") or 0),
            "headshot_action": str(inf_t.get("tier2_action") or "read"),
            "headshot_provider": str(inf_t.get("tier2_provider") or ""),
            "headshot_model": str(inf_t.get("tier2_model") or ""),
            "headshot_fallback_reason": str(inf_t.get("tier2_fallback_reason") or ""),
        }

        ev_targets = pack_obj.targets
        ev_cands = pack_obj.candidates
        ev_tests = pack_obj.tests
        ev_inf_t = inf_t

        target_set_sig = pack_obj.target_set_sig or headshot.compute_target_set_signature(ev_targets, ev_cands)
        cur_target_paths = sorted(
            {
                str(t.get("path") or "").replace("\\", "/").lstrip("./").lower()
                for t in list(ev_targets or []) + list(ev_cands or [])
                if isinstance(t, dict) and str(t.get("path") or "").strip()
            }
        )

        # Re-read latest persisted blackboard right before dedupe so concurrent/burst hook invocations
        # cannot double-inject the same pack before the first write becomes visible.
        live_board = prev_board if isinstance(prev_board, dict) else {}
        try:
            fresh_b = collab_blackboard.load_blackboard(rid, base_dir=cdir)
            if isinstance(fresh_b, dict) and fresh_b:
                live_board = fresh_b
        except Exception:
            pass

        live_inj_step = str(live_board.get("headshot_injected_step") or prev_inj_step or "")
        live_inj_hash = str(live_board.get("headshot_injected_hash") or prev_inj_hash or "")
        live_inj_prompt = str(live_board.get("headshot_injected_prompt_hash") or prev_inj_prompt or "")
        prev_pack_rec = live_board.get("last_headshot_pack") if isinstance(live_board.get("last_headshot_pack"), dict) else {}
        live_inj_tsig = str(live_board.get("headshot_injected_target_sig") or "")
        if not live_inj_tsig:
            live_inj_tsig = str(prev_pack_rec.get("target_set_sig") or "") or headshot.compute_target_set_signature(
                prev_pack_rec.get("targets") or [],
                prev_pack_rec.get("candidates") or [],
            )
        live_inj_paths = {
            str(p).replace("\\", "/").lstrip("./").lower()
            for p in (live_board.get("headshot_injected_paths") or [])
            if str(p or "").strip()
        }
        prev_pack_stale = bool(prev_pack_rec) and not headshot.validate_cached_headshot_pack(prev_pack_rec, ws_cwd)
        same_target_set = bool(
            (target_set_sig and live_inj_tsig and target_set_sig == live_inj_tsig)
            or (pack_hash and live_inj_hash and pack_hash == live_inj_hash)
        )
        same_turn = bool(user_step and live_inj_step and user_step == live_inj_step)
        same_prompt = bool(prompt_hash and live_inj_prompt and prompt_hash == live_inj_prompt)
        has_material_new_path = bool(cur_target_paths and any(p not in live_inj_paths for p in cur_target_paths))
        coords_shifted_on_disk = bool(prev_pack_stale and pack_hash and pack_hash != live_inj_hash)

        prev_tool_outcomes = list(live_board.get("headshot_last_tool_outcomes") or []) if isinstance(live_board, dict) else []
        cur_tool_outcomes = list(session_ctx.get("recent_tool_outcomes") or []) if isinstance(session_ctx, dict) else []
        prev_blockers = list(live_board.get("headshot_last_blockers") or []) if isinstance(live_board, dict) else []
        cur_blockers = list(session_ctx.get("open_blockers") or []) if isinstance(session_ctx, dict) else []

        delta_reason = ""
        if mid_task_refresh and prev_pack_rec:
            has_mat_delta, delta_reason, delta_ev = headshot.compute_material_delta(
                prev_pack_rec,
                pack_obj,
                prev_tool_outcomes=prev_tool_outcomes,
                cur_tool_outcomes=cur_tool_outcomes,
                prev_blockers=prev_blockers,
                cur_blockers=cur_blockers,
            )
            if not has_mat_delta:
                is_dup_injection = True
            else:
                is_dup_injection = False
                if delta_reason:
                    prev_tool_norm = {headshot._norm_ws_for_quote(str(x)).lower() for x in prev_tool_outcomes if str(x).strip()}
                    new_tool_fails = [
                        str(x)
                        for x in cur_tool_outcomes
                        if headshot._norm_ws_for_quote(str(x)).lower() not in prev_tool_norm
                        and headshot._is_actionable_mid_refresh_failure(str(x))
                    ]
                    prev_blk_norm = {headshot._norm_ws_for_quote(str(x)).lower() for x in prev_blockers if str(x).strip()}
                    new_blks = [
                        str(x)
                        for x in cur_blockers
                        if headshot._norm_ws_for_quote(str(x)).lower() not in prev_blk_norm
                    ]
                    prev_hashes_map = {
                        str(k).replace("\\", "/").lstrip("./").strip().lower(): str(v)
                        for k, v in ((prev_pack_rec.get("file_content_hashes") or {}) if isinstance(prev_pack_rec.get("file_content_hashes"), dict) else {}).items()
                        if str(k).strip()
                    }
                    cur_hashes_map = {
                        str(k).replace("\\", "/").lstrip("./").strip().lower(): str(v)
                        for k, v in (pack_obj.file_content_hashes or {}).items()
                        if str(k).strip()
                    }
                    changed_code_paths = {
                        p for p, h in cur_hashes_map.items()
                        if not headshot._is_doc_or_md_rel(p) and p in prev_hashes_map and prev_hashes_map[p] != h
                    }
                    changed_targets = [
                        t
                        for t in (pack_obj.targets or [])
                        if isinstance(t, dict)
                        and str(t.get("path") or "").replace("\\", "/").lstrip("./").lower() in changed_code_paths
                    ]
                    unseen_targets = [
                        t
                        for t in (pack_obj.targets or [])
                        if isinstance(t, dict)
                        and str(t.get("path") or "").replace("\\", "/").lstrip("./").lower() not in live_inj_paths
                        and not headshot._is_doc_or_md_rel(str(t.get("path") or ""))
                    ]
                    rendered = headshot.render_mid_task_delta_pack(
                        sid=rid,
                        delta_reason=delta_reason,
                        delta_evidence=delta_ev,
                        new_tool_failures=new_tool_fails,
                        new_blockers=new_blks,
                        impact_summary=pack_obj.preread_summary,
                        changed_targets=changed_targets,
                        new_targets=unseen_targets,
                        limitation=pack_obj.preread_limitation,
                    )
                    telem["headshot_bytes"] = len(rendered.encode("utf-8", errors="replace"))
        else:
            is_dup_injection = (
                (same_turn and not mid_task_refresh)
                or (same_prompt and same_target_set and not is_followup_msg and not coords_shifted_on_disk)
            )
        if is_dup_injection:
            telem["headshot_skipped_reason"] = "already_injected"
            if mid_task_refresh:
                try:
                    _skip_patch: dict[str, Any] = {
                        "headshot_last_diff_sig": cur_diff_sig or "__clean__",
                        "headshot_last_code_mods_sig": cur_code_mods_sig,
                        "headshot_last_tool_outcomes": cur_tool_outcomes[:12],
                        "headshot_last_blockers": cur_blockers[:6],
                        "last_headshot_pack": pack_obj.to_board_record(str(ws_cwd), prompt_hash),
                    }
                    _mid_tk_dup = str(
                        user_step
                        or (prev_board.get("headshot_injected_step") if isinstance(prev_board, dict) else "")
                        or (prev_board.get("last_user_step") if isinstance(prev_board, dict) else "")
                        or (prev_board.get("headshot_injected_prompt_hash") if isinstance(prev_board, dict) else "")
                        or prompt_hash
                    ).strip()
                    _skip_patch.update(
                        _build_mid_refresh_state_patch(
                            prev_board,
                            turn_key=_mid_tk_dup,
                            trigger_fp=mid_trigger_fp,
                            trigger_fails=mid_trigger_fails,
                            trigger_blockers=mid_trigger_blockers,
                            trigger_diff=mid_trigger_diff,
                        )
                    )
                    collab_blackboard.update_blackboard(rid, _skip_patch, base_dir=cdir)
                except Exception:
                    pass
            _emit_hs_event(
                injected=False,
                reused=False,
                pack_hash_val=pack_hash,
                source_val=str(telem.get("headshot_source") or "none"),
                latency_val=float(telem.get("headshot_ms") or 0.0),
                pack_bytes_val=0,
                targets_val=ev_targets,
                candidates_val=ev_cands,
                tests_val=ev_tests,
                graph_expanded_val=bool(telem.get("headshot_graph_expanded")),
                inf_t_val=ev_inf_t,
                skipped_reason_val="already_injected",
            )
            return "", telem, ""

        board_hs_patch: dict[str, Any] = {
            "headshot_injected_hash": pack_hash,
            "headshot_injected_target_sig": target_set_sig,
            "headshot_injected_paths": cur_target_paths[:10],
            "headshot_injected_prompt_hash": prompt_hash,
            "headshot_last_diff_sig": cur_diff_sig or "__clean__",
            "headshot_last_code_mods_sig": cur_code_mods_sig,
            "headshot_last_tool_outcomes": cur_tool_outcomes[:12],
            "headshot_last_blockers": cur_blockers[:6],
            # Written strictly as isolated telemetry metadata (NEVER read by resolver for carry-over)
            "last_headshot_pack": pack_obj.to_board_record(str(ws_cwd), prompt_hash),
        }
        if user_step:
            board_hs_patch["headshot_injected_step"] = user_step
        if mid_task_refresh:
            _mid_tk_inj = str(
                user_step
                or (prev_board.get("headshot_injected_step") if isinstance(prev_board, dict) else "")
                or (prev_board.get("last_user_step") if isinstance(prev_board, dict) else "")
                or (prev_board.get("headshot_injected_prompt_hash") if isinstance(prev_board, dict) else "")
                or prompt_hash
            ).strip()
            board_hs_patch.update(
                _build_mid_refresh_state_patch(
                    prev_board,
                    turn_key=_mid_tk_inj,
                    trigger_fp=mid_trigger_fp,
                    trigger_fails=mid_trigger_fails,
                    trigger_blockers=mid_trigger_blockers,
                    trigger_diff=mid_trigger_diff,
                )
            )
            board_hs_patch["headshot_last_ms"] = float(telem.get("headshot_ms") or 0.0)
        else:
            board_hs_patch["headshot_mid_refresh_step"] = ""
            board_hs_patch["headshot_mid_seen_fps"] = []
            board_hs_patch["headshot_mid_handled_fails"] = []
            board_hs_patch["headshot_mid_handled_blockers"] = []
            board_hs_patch["headshot_mid_handled_diffs"] = []
            board_hs_patch["headshot_last_ms"] = float(telem.get("headshot_ms") or 0.0)

        _committed = [False]

        def _commit_headshot_injection(
            *,
            delivered: bool = True,
            reason: str = "",
            delivered_text: str | None = None,
        ) -> None:
            if _committed[0]:
                return
            _committed[0] = True
            verify_payload = rendered if delivered_text is None else str(delivered_text or "")
            if delivered and delivered_text is not None and (not verify_payload or (rendered and rendered not in verify_payload)):
                delivered = False
                reason = reason or "delivered_payload_mismatch"
            if not delivered:
                if rid and not mid_task_refresh:
                    headshot.disarm_headshot_compliance_gate(
                        sid=rid,
                        reason=f"aborted:{reason or 'delivery_aborted'}",
                        data_dir=data_dir,
                    )
                _emit_hs_event(
                    injected=False,
                    reused=False,
                    pack_hash_val=pack_hash,
                    source_val=str(telem.get("headshot_source") or "none"),
                    latency_val=float(telem.get("headshot_ms") or 0.0),
                    pack_bytes_val=int(telem.get("headshot_bytes") or 0),
                    targets_val=ev_targets,
                    candidates_val=ev_cands,
                    tests_val=ev_tests,
                    graph_expanded_val=bool(telem.get("headshot_graph_expanded")),
                    inf_t_val=ev_inf_t,
                    skipped_reason_val=reason or "delivery_aborted",
                )
                return
            try:
                collab_blackboard.update_blackboard(rid, board_hs_patch, base_dir=cdir)
            except Exception:
                pass
            _credited_entries: list[dict[str, Any]] = []
            _credited_ranges_by_key: dict[str, list[tuple[int, int]]] = {}
            _credited_event_slices: list[dict[str, Any]] = []
            _delivered_verbatim = list(pack_obj.verified_render_slices or [])
            if _delivered_verbatim and verify_payload:
                try:
                    from .edit_guards import (
                        _merge_ranges,
                        _norm_key,
                        default_read_tracker,
                        is_valid_file_sig,
                    )

                    _slice_tuples: list[tuple[Path, int, int, str | None, str]] = []
                    for _vs in _delivered_verbatim:
                        if not isinstance(_vs, dict) or not _vs.get("credit_eligible"):
                            continue
                        _ap = str(_vs.get("abs_path") or "").strip()
                        _rs = _vs.get("read_sig")
                        _blk = str(_vs.get("block") or "")
                        _s_ln = int(_vs.get("start_line") or 0)
                        _e_ln = int(_vs.get("end_line") or 0)
                        if (
                            _ap
                            and _blk
                            and _s_ln > 0
                            and _e_ln >= _s_ln
                            and is_valid_file_sig(_rs)
                        ):
                            _slice_tuples.append(
                                (Path(_ap), _s_ln, _e_ln, str(_rs), _blk)
                            )
                    if _slice_tuples:
                        _credited_entries = default_read_tracker.record_verified_slices_detailed(
                            _slice_tuples,
                            rendered=verify_payload,
                            base_root=Path(ws_cwd),
                        )
                        ws_root_res = Path(ws_cwd).resolve()
                        for _ce in _credited_entries:
                            _ck = str(_ce.get("key") or "")
                            _cs = int(_ce.get("start_line") or 0)
                            _ce_ln = int(_ce.get("end_line") or 0)
                            _cp = _ce.get("path")
                            if _ck and _cs > 0 and _ce_ln >= _cs:
                                _credited_ranges_by_key[_ck] = _merge_ranges(
                                    _credited_ranges_by_key.get(_ck, []) + [(_cs, _ce_ln)]
                                )
                                _rel_s = ""
                                if isinstance(_cp, Path):
                                    try:
                                        _rel_s = _cp.resolve().relative_to(ws_root_res).as_posix()
                                    except (OSError, ValueError):
                                        _rel_s = _cp.name
                                _credited_event_slices.append(
                                    {"path": _rel_s, "start_line": _cs, "end_line": _ce_ln}
                                )
                except Exception:
                    _credited_entries = []
                    _credited_ranges_by_key = {}
                    _credited_event_slices = []
                if rid and _credited_entries:
                    try:
                        from . import headshot_anti_reread as _hs_ar_commit

                        _hs_ar_commit.record_delivered_headshot_evidence(
                            sid=rid,
                            pack_hash=pack_hash,
                            verified_render_slices=_delivered_verbatim,
                            verify_payload=verify_payload,
                            workspace=ws_cwd,
                            prompt_hash=prompt_hash,
                            is_delta=bool(mid_task_refresh),
                            data_dir=data_dir,
                        )
                    except Exception:
                        pass
            _credited_slices_count = len(_credited_entries)

            def _target_covered_by_delivered_verbatim(tgt: dict[str, Any]) -> bool:
                if not _credited_ranges_by_key:
                    return False
                _tp_raw = str(tgt.get("path") or "").strip()
                _ts = int(tgt.get("start_line") or 0)
                _te = int(tgt.get("end_line") or 0)
                if not _tp_raw or _ts <= 0 or _te < _ts:
                    return False
                try:
                    from .edit_guards import _norm_key, _ranges_cover

                    _cand = Path(_tp_raw)
                    if not _cand.is_absolute():
                        _cand = Path(ws_cwd) / _cand
                    _tkey = _norm_key(_cand.resolve())
                except (OSError, RuntimeError, ValueError):
                    return False
                _rngs = _credited_ranges_by_key.get(_tkey)
                return bool(_rngs and _ranges_cover(_rngs, _ts, _te))

            _t2_st_gate = str(ev_inf_t.get("tier2_status") or "").strip().lower()
            _t2_fb_gate = str(ev_inf_t.get("tier2_fallback_reason") or "").strip()
            _high_conf_targets = [
                t for t in (ev_targets or [])
                if isinstance(t, dict)
                and str(t.get("path") or "").strip()
                and str(t.get("confidence") or "").upper() in ("LLM_VERIFIED", "EXPLICIT", "VERIFIED", "HIGH")
            ]
            _unread_high_conf_targets = [
                t for t in _high_conf_targets
                if not _target_covered_by_delivered_verbatim(t)
            ]
            _is_self_host_ws = _self_host_bypass_for_payload({"workspacePath": str(ws_cwd)})
            _gate_eligible = bool(
                _unread_high_conf_targets
                and _t2_st_gate == "accepted"
                and (not _t2_fb_gate or _t2_fb_gate == "plain_text_retry")
                and not _is_self_host_ws
            )
            _gate_off_rsn = (
                "" if _gate_eligible
                else (
                    "self_host" if _is_self_host_ws
                    else (
                        f"tier2_{_t2_st_gate or 'not_accepted'}" if _t2_st_gate != "accepted"
                        else (
                            "fallback" if _t2_fb_gate
                            else ("verbatim_delivered" if _high_conf_targets else "no_high_conf_targets")
                        )
                    )
                )
            )
            headshot.record_headshot_pack_pending(
                sid=rid,
                pack_hash=pack_hash,
                targets=list(_unread_high_conf_targets if _gate_eligible else (list(ev_targets or []) + list(ev_cands or []))),
                delivered_verbatim_slices=list(_delivered_verbatim or []),
                workspace=ws_cwd,
                data_dir=data_dir,
                gate_eligible=_gate_eligible,
                gate_reason_off=_gate_off_rsn,
                prompt_hash=prompt_hash,
                gate_is_delta=bool(mid_task_refresh),
                related_tests=list(ev_tests or []),
            )
            _verbatim_bytes_delivered = sum(
                len(str(_vs.get("block") or "").encode("utf-8", errors="replace"))
                for _vs in _delivered_verbatim
                if isinstance(_vs, dict) and str(_vs.get("block") or "")
            )
            _emit_hs_event(
                injected=True,
                reused=False,
                pack_hash_val=pack_hash,
                source_val=str(telem.get("headshot_source") or "none"),
                latency_val=float(telem.get("headshot_ms") or 0.0),
                pack_bytes_val=int(telem.get("headshot_bytes") or 0),
                targets_val=ev_targets,
                candidates_val=ev_cands,
                tests_val=ev_tests,
                graph_expanded_val=bool(telem.get("headshot_graph_expanded")),
                inf_t_val=ev_inf_t,
                rendered_val=rendered,
                verbatim_slice_count_val=len(_delivered_verbatim),
                verbatim_bytes_val=_verbatim_bytes_delivered,
                credited_slices_count_val=_credited_slices_count,
                credited_slices_val=_credited_event_slices,
                gate_reason_off_val=_gate_off_rsn,
            )

        if defer_commit_out is not None:
            defer_commit_out["commit"] = _commit_headshot_injection
        else:
            _commit_headshot_injection(delivered=True)
        return rendered, telem, pack_hash
    except Exception as exc:
        if rid and not mid_task_refresh:
            headshot.disarm_headshot_compliance_gate(sid=rid, reason=f"error:{type(exc).__name__}", data_dir=data_dir)
        _emit_hs_event(injected=False, skipped_reason_val=f"error:{type(exc).__name__}")
        return "", _empty_headshot_telemetry(f"error:{type(exc).__name__}"), ""

_PRE_INVOCATION_DELIVERY_BUDGET_SEC = 182.0


def _pre_invocation_delivery_budget_sec() -> float:
    raw = (os.environ.get("FROSTBYTE_PRE_INVOCATION_BUDGET_SEC") or "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return _PRE_INVOCATION_DELIVERY_BUDGET_SEC


def _extract_delivered_headshot_payload(resp: Any, block: str) -> str:
    """Return the final systemMessage containing the complete Head-Shot *block*, else ''."""
    if not isinstance(resp, dict) or not block:
        return ""
    steps = resp.get("injectSteps")
    if not isinstance(steps, list):
        return ""
    needle = "[FrostByte Head-Shot Target Pack"
    for st in steps:
        if isinstance(st, dict) and isinstance(st.get("systemMessage"), dict):
            msg = str(st["systemMessage"].get("systemMessage") or "")
            if needle in msg and block in msg:
                return msg
    return ""


def _response_contains_headshot(resp: Any, block: str) -> bool:
    return bool(_extract_delivered_headshot_payload(resp, block))


def _handle_pre_invocation_with_commit(
    payload: dict[str, Any] | None = None,
    *,
    config: Config | None = None,
    t0: float | None = None,
    delivery_budget_sec: float | None = None,
) -> tuple[dict[str, Any], Any]:
    """Build PreInvocation response and return a delivery-verified Head-Shot commit callback."""
    start_ts = float(t0) if t0 is not None else time.monotonic()
    budget = float(delivery_budget_sec) if delivery_budget_sec is not None else _pre_invocation_delivery_budget_sec()
    meta: dict[str, Any] = {}
    resp = _handle_pre_invocation_core(payload, config=config, _meta=meta)
    hs_block = str(meta.get("headshot_block") or "")
    hs_commit = meta.get("headshot_commit")
    hs_hash = str(meta.get("headshot_pack_hash") or "")
    ws_cwd_hs = meta.get("ws_cwd")
    prompt_hs = str(meta.get("prompt") or "")
    hs_merged_ok = False
    hs_abort_reason = ""

    if hs_block:
        if (time.monotonic() - start_ts) >= budget:
            hs_abort_reason = "hook_budget_exceeded"
        else:
            try:
                resp = _merge_with_headshot(resp, hs_block)
                hs_merged_ok = _response_contains_headshot(resp, hs_block)
                if not hs_merged_ok:
                    hs_abort_reason = "not_in_inject_steps"
            except Exception:
                hs_abort_reason = "merge_failed"

    if meta.get("new_user_turn"):
        try:
            ws_cwd = meta.get("ws_cwd")
            if isinstance(ws_cwd, Path):
                curr_git = _probe_live_git_state(
                    ws_cwd,
                    explicit_cwd=bool(meta.get("explicit_cwd")),
                    is_pytest=bool(meta.get("is_pytest")),
                )
                if curr_git is not None:
                    rid = str(meta.get("rid") or "default")
                    cdir = meta.get("cdir")
                    try:
                        from . import collab_blackboard

                        collab_blackboard.update_blackboard(rid, {"last_git_state": curr_git}, base_dir=cdir)
                    except Exception:
                        pass
                    notice = _build_live_git_state_notice(
                        curr_git,
                        meta.get("prev_git"),
                        prompt=str(meta.get("prompt") or ""),
                        rid=rid,
                    )
                    if notice:
                        resp = _attach_live_git_notice(resp, notice)
        except Exception:
            pass

    _finalized = [False]

    def _finalize(*, delivered: bool = True, reason: str = "") -> None:
        if _finalized[0]:
            return
        _finalized[0] = True
        if not callable(hs_commit):
            return
        elapsed = time.monotonic() - start_ts
        final_delivered_msg = _extract_delivered_headshot_payload(resp, hs_block) if hs_block else ""
        if not delivered or not hs_merged_ok or not final_delivered_msg or elapsed >= budget:
            fail_reason = reason or hs_abort_reason or (
                "hook_budget_exceeded" if elapsed >= budget else "not_in_inject_steps"
            )
            hs_commit(delivered=False, reason=fail_reason)
            return
        try:
            hs_commit(delivered=True, delivered_text=final_delivered_msg)
        except TypeError:
            hs_commit(delivered=True)
        if hs_hash and isinstance(ws_cwd_hs, Path):
            try:
                from . import headshot as _hs_mod

                _hs_mod.record_headshot_dedupe(ws_cwd_hs, prompt_hs, hs_hash)
            except Exception:
                pass

    return resp, _finalize


def handle_pre_invocation(
    payload: dict[str, Any] | None = None,
    *,
    config: Config | None = None,
) -> dict[str, Any]:
    """Build Antigravity PreInvocation injectSteps JSON for smart routing, Blackboard advisories, and strict live Git-state checks (fail-open -> {})."""
    resp, finalize_hs = _handle_pre_invocation_with_commit(payload, config=config)
    finalize_hs(delivered=True)
    return resp
def _handle_pre_invocation_core(
    payload: dict[str, Any] | None = None,
    *,
    config: Config | None = None,
    _meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Core PreInvocation router & Blackboard handler (fail-open -> {}).

    Routes: tools (Main IDE executes; optional native-debate prespin),
    hybrid_pack (evidence pack + native gemini-3-flash Senior Reviewer
    debate, packet returns as a board advisory), helper_direct (flash-lite
    answers inline), skip/auto (no injection / Main decides).
    """
    try:
        from . import collab_blackboard, smart_router

        data = payload if isinstance(payload, dict) else {}
        raw_key = str(
            data.get("conversationId")
            or data.get("trajectoryId")
            or data.get("cascadeId")
            or data.get("sessionId")
            or data.get("session_id")
            or data.get("sessionKey")
            or data.get("session_key")
            or ""
        ).strip()
        rid = collab_blackboard.validate_session_key(raw_key) if raw_key else "default"

        env_collab_dir = (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip()
        if env_collab_dir:
            cdir: Path | None = Path(env_collab_dir).expanduser().resolve()
        elif config is not None:
            cdir = (Path(config.data_dir).expanduser().resolve() / "collab").resolve()
        else:
            cdir = collab_blackboard.resolve_collab_dir()

        env_mitm_dir = (os.environ.get("FROSTBYTE_MITM_DIR") or "").strip()
        if env_mitm_dir:
            mdir: Path | None = Path(env_mitm_dir).expanduser().resolve()
        elif config is not None:
            mdir = (Path(config.data_dir).expanduser().resolve() / "mitm").resolve()
        else:
            mdir = Config.from_env().data_dir / "mitm"

        is_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        allow_bg = not is_pytest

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

        _hs_telemetry: dict[str, Any] = _empty_headshot_telemetry()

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
            outcome: str = "",
            router_ms: int | None = None,
            headshot_fields: dict[str, Any] | None = None,
        ) -> None:
            hs_data = headshot_fields if headshot_fields is not None else _hs_telemetry
            entry = {
                "conversation_id": rid,
                "invocation_num": inv_idx,
                "route": route_val,
                "reason": reason_val,
                "model": model_val,
                "injected": injected_val,
                "prompt_preview": prompt[:280],
                "router_source": router_source,
                "router_model": router_model,
                "helper_error": helper_error,
                "outcome": outcome,
                "router_ms": router_ms,
                **hs_data,
            }
            _append_auto_route_log(cdir, entry)

        parent_cid = str(data.get("parentConversationId") or data.get("parent_conversation_id") or "").strip()
        if parent_cid:
            return {}

        auto_enabled, policy = smart_router.auto_route_policy()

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

        # Non-blocking (<25ms) Shared Blackboard advisory / escalation path for follow-up or resumed steps
        if inv_num != 0 or is_resumed_step:
            board = prev_board
            if board.get("escalation_flag"):
                reason = str(board.get("last_escalation_reason") or "reviewer_incomplete")
                collab_blackboard.update_blackboard(rid, {"escalation_flag": False, "last_escalation_reason": ""}, base_dir=cdir)
                esc_msg = (
                    f"[FrostByte Auto-Escalation | reason={reason} | fb_sid={rid}] "
                    "Senior Reviewer could not complete with local context. Proceed directly with local workspace tools."
                )
                return {"injectSteps": [{"systemMessage": {"systemMessage": esc_msg}}]}
            # CIE build tree ready -> surface it at the START of the turn (before any tool-call)
            # so the queued idea tree gets implemented immediately rather than after the turn.
            if board.get("cie_build_pending"):
                _cie_note = collab_blackboard.next_cie_build_note(rid, base_dir=cdir)
                if _cie_note:
                    return {"injectSteps": [{"systemMessage": {"systemMessage": _cie_note}}]}
            _is_collab_arch = collab_blackboard.architecture_mode() == "collaboration"
            note = None
            for _ in range(8):
                cand_note = collab_blackboard.pop_next_advisory_note(
                    rid,
                    expected_goal=(goal_norm or None),
                    base_dir=cdir,
                )
                if not cand_note:
                    break
                _ntxt_all = str(cand_note.get("text") or "").strip()
                if not _ntxt_all or re.match(r"^no\s+intervention\s+needed\b", _ntxt_all, re.IGNORECASE):
                    continue
                if not _is_collab_arch:
                    _ntxt = _ntxt_all
                    if _ntxt.startswith("[Review Incomplete"):
                        continue
                    if (
                        _ntxt.startswith("[FrostByte Debate Packet")
                        and (
                            "Status: waiting_main" in _ntxt
                            or "Status: no_progress" in _ntxt
                            or "waiting_for=main" in _ntxt
                        )
                        and "Open objections" not in _ntxt
                        and "FIX_NEEDED" not in _ntxt
                    ):
                        continue
                note = cand_note
                break
            if note:
                note_purpose = str(note.get("purpose") or "consult")
                warn_tag = (
                    " (warn-only, non-blocking — verify types/config locally before applying)"
                    if (note_purpose == "post_fix_review" and not _is_collab_arch)
                    else ""
                )
                adv_msg = (
                    f"[FrostByte Smart Collab Advisory{warn_tag} | purpose={note_purpose} "
                    f"| source={note.get('source') or 'reviewer'} | model={note.get('model') or 'gemini-3-flash'} | fb_sid={rid}]\n"
                    f"{note.get('text') or ''}"
                )
                return {"injectSteps": [{"systemMessage": {"systemMessage": adv_msg}}]}
            # Mid-loop Stage-2 trigger: only when post_fix_review is enabled
            # (opt-in via FROSTBYTE_POST_FIX_REVIEW=1 or FROSTBYTE_ARCHITECTURE=collaboration).
            if (
                allow_bg
                and auto_enabled
                and collab_blackboard.post_fix_review_enabled()
                and policy in ("smart", "aggressive")
                and (str(board.get("last_route") or "") == "tools" or bool(board.get("requires_post_review")))
                and bool(board.get("requires_post_review"))
            ):
                ws_raw = str(board.get("workspace_cwd") or "").strip()
                ws_path = Path(ws_raw) if ws_raw else None
                pending_rev = board.get("pending_collab_job") or board.get("pending_web_task")
                pending_rev = pending_rev if isinstance(pending_rev, dict) else {}
                rev_already_running = (
                    str(pending_rev.get("status") or "") == "running"
                    and str(pending_rev.get("purpose") or "") == "post_fix_review"
                )
                test_info = board.get("last_test_summary") if isinstance(board.get("last_test_summary"), dict) else {}
                test_in_flight = (
                    bool(str(test_info.get("command") or "").strip())
                    and test_info.get("exit_code") is None
                    and (time.time() - float(test_info.get("updated_at") or board.get("updated_at") or 0.0)) < 300.0
                )
                if (
                    ws_path
                    and ws_path.is_dir()
                    and not rev_already_running
                    and not test_in_flight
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
                            rev_job = {
                                "session_key": rid,
                                "purpose": "post_fix_review",
                                "prompt": rev_prompt,
                                "diff_hash": cur_diff_hash,
                                "max_hops": 5,
                                "timeout": 180,
                                "collab_dir": str(cdir) if cdir else None,
                                "mitm_dir": str(mdir) if mdir else None,
                                "cwd": str(ws_path),
                            }
                            if not _try_dashboard_collab_dispatch(rev_job, timeout_sec=0.35).get("task_id"):
                                smart_router.trigger_collab_job_async(rev_job, allow_subprocess=True)
            # Mid-task Head-Shot refresh on follow-up invocations ONLY when workspace diff/modified
            # files actually changed since the last Head-Shot pack (bounded, anti-spam, cache-safe).
            try:
                explicit_fup = _has_explicit_workspace_cwd(data)
                if explicit_fup and isinstance(board, dict):
                    has_active_work = bool(
                        str(board.get("primary_goal") or "").strip()
                        or board.get("last_headshot_pack")
                        or board.get("modified_files")
                        or board.get("task_active")
                    )
                    if has_active_work:
                        ws_fup = _extract_workspace_cwd(data)
                        from . import cbm_bridge as _cbm_fup

                        ws_norm_fup = _cbm_fup._norm_path_key(ws_fup)
                        prev_prim_fup = str(board.get("primary_goal") or board.get("goal_summary") or "").strip()
                        sctx_fup, cur_diff_fup = _collect_headshot_session_context(
                            ws_cwd=ws_fup,
                            prev_board=board,
                            primary_goal_now=prev_prim_fup,
                            prev_primary=prev_prim_fup,
                            explicit_cwd=True,
                            ws_norm=ws_norm_fup,
                            rid=rid,
                            transcript_path=t_path,
                            current_user_step=user_step,
                            current_prompt=prompt or prev_prim_fup,
                        )
                        prev_diff_fup = str(board.get("headshot_last_diff_sig") or "")
                        prev_hs_fup = board.get("last_headshot_pack") if isinstance(board.get("last_headshot_pack"), dict) else {}
                        prev_target_paths = {
                            str(t.get("path") or "").replace("\\", "/").lstrip("./").lower()
                            for t in (prev_hs_fup.get("targets") or [])
                            if isinstance(t, dict)
                        }
                        from . import headshot as _hs_fup

                        if not _hs_fup.headshot_enabled():
                            return {}

                        eff_mid_turn_key = str(
                            user_step
                            or board.get("headshot_injected_step")
                            or board.get("last_user_step")
                            or board.get("headshot_injected_prompt_hash")
                            or ""
                        ).strip()
                        mid_trig = _compute_mid_refresh_trigger(
                            board,
                            sctx_fup,
                            cur_diff_sig=cur_diff_fup,
                            ws_cwd=ws_fup,
                            turn_key=eff_mid_turn_key,
                        )
                        if mid_trig.get("should_run"):
                            _hs_commit_box_f: dict[str, Any] = {}
                            hs_blk_f, hs_tel_f, hs_hash_f = _resolve_pre_invocation_headshot(
                                prompt=prompt or prev_prim_fup,
                                ws_cwd=ws_fup,
                                rid=rid,
                                cdir=cdir,
                                prev_board=board,
                                is_followup_msg=True,
                                primary_goal_now=prev_prim_fup,
                                prev_primary=prev_prim_fup,
                                user_step=user_step,
                                explicit_cwd=True,
                                is_pytest=is_pytest,
                                mid_task_refresh=True,
                                mitm_dir=mdir,
                                invocation_num=inv_num,
                                transcript_path=t_path,
                                defer_commit_out=_hs_commit_box_f if _meta is not None else None,
                                mid_trigger_fp=str(mid_trig.get("trigger_fp") or ""),
                                mid_trigger_fails=list(mid_trig.get("new_tool_fails") or []),
                                mid_trigger_blockers=list(mid_trig.get("new_blockers") or []),
                                mid_trigger_diff=str(mid_trig.get("diff_sig") or ""),
                            )
                            if hs_blk_f and _meta is not None:
                                _meta["headshot_block"] = hs_blk_f
                                _meta["headshot_pack_hash"] = hs_hash_f
                                _meta["headshot_commit"] = _hs_commit_box_f.get("commit")
                                _meta["ws_cwd"] = ws_fup
                                _meta["prompt"] = prompt or prev_prim_fup
            except Exception:
                pass
            return {}

        if _meta is not None and prompt:
            _meta.update(
                {
                    "new_user_turn": True,
                    "rid": rid,
                    "cdir": cdir,
                    "ws_cwd": _extract_workspace_cwd(data),
                    "explicit_cwd": _has_explicit_workspace_cwd(data),
                    "prompt": prompt,
                    "prev_git": prev_board.get("last_git_state") if isinstance(prev_board, dict) else None,
                    "is_pytest": is_pytest,
                }
            )

        if not auto_enabled or policy == "off":
            if prompt:
                ws_off = _extract_workspace_cwd(data)
                explicit_off = _has_explicit_workspace_cwd(data)
                prev_primary_off = str(prev_board.get("primary_goal") or "").strip() if isinstance(prev_board, dict) else ""
                goal_off = " ".join(prompt.split())[:280]
                is_fup_off = False
                prim_off = goal_off
                _hs_commit_box_off: dict[str, Any] = {}
                hs_blk_off, hs_tel_off, hs_hash_off = _resolve_pre_invocation_headshot(
                    prompt=prompt,
                    ws_cwd=ws_off,
                    rid=rid,
                    cdir=cdir,
                    prev_board=prev_board if isinstance(prev_board, dict) else {},
                    is_followup_msg=is_fup_off,
                    primary_goal_now=prim_off,
                    prev_primary=prev_primary_off,
                    user_step=user_step,
                    explicit_cwd=explicit_off,
                    is_pytest=is_pytest,
                    mitm_dir=mdir,
                    invocation_num=inv_num,
                    transcript_path=t_path,
                    defer_commit_out=_hs_commit_box_off if _meta is not None else None,
                )
                if hs_blk_off:
                    if _meta is not None:
                        _meta["headshot_block"] = hs_blk_off
                        _meta["headshot_pack_hash"] = hs_hash_off
                        _meta["headshot_commit"] = _hs_commit_box_off.get("commit")
                    _log_route(
                        "tools",
                        "auto_route_off_headshot",
                        "local",
                        True,
                        inv_num,
                        router_source="headshot",
                        outcome="headshot_only",
                        headshot_fields=hs_tel_off,
                    )
            return {}
        # Reset per-turn diff circuit breaker on brand-new user prompts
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

        if not prompt:
            return {}

        prev_goal = str(prev_board.get("goal_summary") or "")
        prev_route = str(prev_board.get("last_route") or "")
        ws_cwd = _extract_workspace_cwd(data)
        try:
            decision = smart_router.classify_prompt_hybrid(
                prompt,
                policy=policy,
                mitm_dir=mdir,
                prev_goal=prev_goal,
                prev_route=prev_route,
                workspace_name=ws_cwd.name,
                workspace_cwd=ws_cwd,
                board=prev_board,
            )
        except Exception as _cls_exc:
            decision = {
                "route": "tools",
                "reason": f"router_exc:{type(_cls_exc).__name__}",
                "router_source": "fallback",
                "router_model": "",
                "helper_error": str(_cls_exc)[:120],
                "router_ms": 0,
            }
        route = decision["route"]
        reason = decision["reason"]
        router_src = decision["router_source"]
        router_mdl = str(decision.get("router_model") or "")
        helper_err = str(decision.get("helper_error") or "")
        router_ms = decision["router_ms"]
        reviewer_model = "gemini-3-flash"
        goal_now = " ".join(prompt.split())[:280]
        prev_primary = str(prev_board.get("primary_goal") or "").strip() if isinstance(prev_board, dict) else ""
        is_followup_msg = False
        primary_goal_now = goal_now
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
            # Semantic context is resolved by the LLM; never inherit permissions by regex.
            is_followup_msg = False
            primary_goal_now = goal_now
            board_patch: dict[str, Any] = {
                "goal_summary": goal_now,
                "primary_goal": primary_goal_now,
                "last_route": route,
                "workspace_cwd": str(ws_cwd),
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
            elif route == "hybrid_pack":
                board_patch["last_audit_plan"] = {}
            if re.search(r"\b(?:jangan|don't|do\s+not|no)\s+(?:edit|ubah|modify|write|tulis)\b", goal_now, re.IGNORECASE):
                board_patch["modified_files"] = []
                board_patch["last_exec_summary"] = {}
                board_patch["last_peer_check_diff_hash"] = ""
            prev_plan_cons = collab_blackboard.compute_plan_consensus(prev_board) if isinstance(prev_board, dict) else "none"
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
            collab_blackboard.update_blackboard(rid, board_patch, base_dir=cdir)
            collab_blackboard.append_recent_turn(
                rid, role="user", text=goal_now, route=route, source=router_src, base_dir=cdir
            )
        except Exception:
            pass

        if route == "skip":
            _log_route(route, reason, reviewer_model, False, inv_num,
                       router_source=router_src, router_model=router_mdl,
                       helper_error=helper_err, router_ms=router_ms,
                       headshot_fields=_empty_headshot_telemetry("route_skip"))
            try:
                from . import headshot as _hs_skip_log

                _hs_ddir = config.data_dir if config is not None else None
                if rid:
                    _hs_skip_log.disarm_headshot_compliance_gate(
                        sid=rid,
                        reason=f"route_skip:{reason}" if reason else "route_skip",
                        data_dir=_hs_ddir,
                    )
                if prompt and (not is_pytest or os.environ.get("FROSTBYTE_DATA_DIR")):
                    _hs_skip_log.append_headshot_event(
                        prompt=prompt,
                        workspace=ws_cwd,
                        sid=rid,
                        invocation_num=inv_num,
                        injected=False,
                        source="none",
                        skipped_reason="route_skip",
                        action="skip",
                        reason=f"route_skip:{reason}" if reason else "route_skip",
                        provider="router",
                        model=str(router_mdl or ""),
                        prompt_hash=_hs_skip_log.normalize_prompt_hash(prompt),
                    )
            except Exception:
                pass
            return {}

        if route == "helper_direct":
            direct_ans = str(decision.get("helper_note") or "").strip()
            _log_route(route, reason, router_mdl or "gemini-3.5-flash-lite",
                       bool(direct_ans), inv_num, router_source=router_src,
                       router_model=router_mdl, helper_error=helper_err,
                       outcome="helper_direct", router_ms=router_ms,
                       headshot_fields=_empty_headshot_telemetry("route_helper_direct"))
            try:
                from . import headshot as _hs_hd_log

                _hs_ddir = config.data_dir if config is not None else None
                if rid:
                    _hs_hd_log.disarm_headshot_compliance_gate(
                        sid=rid,
                        reason="route_helper_direct",
                        data_dir=_hs_ddir,
                    )
                if prompt and (not is_pytest or os.environ.get("FROSTBYTE_DATA_DIR")):
                    _hs_hd_log.append_headshot_event(
                        prompt=prompt,
                        workspace=ws_cwd,
                        sid=rid,
                        invocation_num=inv_num,
                        injected=False,
                        source="none",
                        skipped_reason="route_helper_direct",
                        action="skip",
                        reason=f"route_helper_direct:{reason}" if reason else "route_helper_direct",
                        provider="router",
                        model=str(router_mdl or "gemini-3.5-flash-lite"),
                        prompt_hash=_hs_hd_log.normalize_prompt_hash(prompt),
                    )
            except Exception:
                pass
            if prompt and (not is_pytest or os.environ.get("FROSTBYTE_DATA_DIR")):
                return {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": (
                                    f"[FrostByte Helper Direct | mode=helper_direct | model={router_mdl or 'gemini-3.5-flash-lite'} | src={router_src} | fb_sid={rid}] "
                                    "Helper (`gemini-3.5-flash-lite`) answered this standalone prompt directly. "
                                    "If it fits the conversation, present Helper's reply below starting with `[Helper · gemini-3.5-flash-lite]` without invoking local tools; "
                                    "if it misses ongoing chat context (Helper does not see full chat history), ignore it and answer directly from full context:\n\n"
                                    f"<<<HELPER_DIRECT_ANSWER>>>\n{direct_ans}\n<<<END_HELPER_DIRECT_ANSWER>>>"
                                )
                            }
                        }
                    ]
                }
            return {}

        _hs_commit_box: dict[str, Any] = {}
        _hs_block, _hs_telemetry, _hs_pack_hash = _resolve_pre_invocation_headshot(
            prompt=prompt,
            ws_cwd=ws_cwd,
            rid=rid,
            cdir=cdir,
            prev_board=prev_board if isinstance(prev_board, dict) else {},
            is_followup_msg=is_followup_msg,
            primary_goal_now=primary_goal_now,
            prev_primary=prev_primary,
            user_step=user_step,
            explicit_cwd=_has_explicit_workspace_cwd(data),
            is_pytest=is_pytest,
            mitm_dir=mdir,
            invocation_num=inv_num,
            transcript_path=t_path,
            defer_commit_out=_hs_commit_box if _meta is not None else None,
        )
        if _hs_block and _meta is not None:
            _meta["headshot_block"] = _hs_block
            _meta["headshot_pack_hash"] = _hs_pack_hash
            _meta["headshot_commit"] = _hs_commit_box.get("commit")
        try:
            _debate_board = collab_blackboard.load_blackboard(rid, base_dir=cdir)
        except Exception:
            _debate_board = None
        # Reliable expansion arming at the most frequent hook point (every tools call).
        if route == "tools" and isinstance(_debate_board, dict) and not is_pytest:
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
            _maybe_redispatch_gate_hold(rid, cdir=cdir, board=_debate_board, ws_cwd=ws_cwd, mdir=mdir)
        if (
            route == "tools"
            and isinstance(_debate_board, dict)
            and bool(_debate_board.get("expansion_due"))
            and str(_debate_board.get("expansion_state") or "") in ("armed", "idle", "")
            and not is_pytest
        ):
            # Ronde B trigger: plan delivered AND Stage-2 LGTM'd -> ask the
            # Reviewer for adjacent value (job claims the board atomically).
            try:
                smart_router.trigger_collab_job_async({
                    "session_key": rid,
                    "purpose": "expansion",
                    "prompt": "expansion review",
                    "collab_dir": str(cdir) if cdir else None,
                    "mitm_dir": str(mdir) if mdir else None,
                    "cwd": str(ws_cwd) if ws_cwd else None,
                })
            except Exception:
                pass
        if (
            route == "tools"
            and collab_blackboard.architecture_mode() == "collaboration"
            and isinstance(_debate_board, dict)
            and str(_debate_board.get("debate_status") or "").strip().lower() == "waiting_main"
        ):
            packet_txt = collab_blackboard.format_execution_brief(_debate_board)
            _pkt_h = hashlib.sha1(packet_txt.encode("utf-8", errors="replace")).hexdigest()[:12]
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
                "- lingering blocker: if the Reviewer keeps answering 'partially_resolved' on a blocker that needs local verification, do NOT loop revision rounds - verify it yourself and respond with --response-to, or explicitly accept the risk via a --json DebateTurn payload "
                "with responses[].disposition='accepted_risk' and a rationale (accepted_risk closes the objection; a bare agree does not).\n"
                "- silence never blocks you: a challenger holds the gate only inside its dissent window; after that your plan stands "
                "with the dissent recorded.\n"
            )
            _log_route(route, reason, reviewer_model, True, inv_num,
                       router_source=router_src, router_model=router_mdl,
                       helper_error=helper_err, outcome="debate_waiting_main",
                       router_ms=router_ms)
            return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}

        if route == "tools":
            det_res = (
                smart_router.try_run_deterministic_check(prompt, cwd=ws_cwd)
                if policy in ("smart", "aggressive") and not is_pytest
                else None
            )
            if det_res and det_res.get("output"):
                det_lbl = str(det_res.get("label") or "local_check")
                det_out = str(det_res.get("output") or "")
                if _meta is not None:
                    _meta.pop("headshot_block", None)
                    _meta.pop("headshot_pack_hash", None)
                _log_route("direct_runner", f"deterministic:{det_lbl}", "local", True, inv_num,
                           router_source=router_src, router_model=router_mdl,
                           helper_error=helper_err, outcome="direct_runner_answered",
                           router_ms=router_ms,
                           headshot_fields=_empty_headshot_telemetry("direct_runner"))
                return {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": (
                                    f"[FrostByte Reviewer ANSWER READY | mode=direct_runner | model=local-runner | src=direct_runner | fb_sid={rid}] "
                                    f"Deterministic check `{det_lbl}` completed locally (0 IDE API tokens). Present ONLY the output below concisely:\n\n"
                                    f"<<<REVIEWER_ANSWER>>>\n```text\n{det_out}\n```\n<<<END_REVIEWER_ANSWER>>>"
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
                _log_route(route, reason, reviewer_model, True, inv_num,
                           router_source=router_src, router_model=router_mdl,
                           helper_error=helper_err, outcome="tools_with_audit_plan",
                           router_ms=router_ms)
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
                    f"[FrostByte Mini-Team Handoff | Executor Turn | From Senior Reviewer ({audit_plan.get('model') or reviewer_model}) | fb_sid={rid}]\n"
                    f"{gate_txt}\n\n"
                    "Proposed plan:\n"
                    f"{str(audit_plan.get('text') or '')[:1500]}{debate_sec}"
                )
                return {"injectSteps": [{"systemMessage": {"systemMessage": plan_msg}}]}
            prespin_dispatched = False
            if decision.get("plan_prespin") and allow_bg and _bg_verifier_dispatch_enabled(mitm_dir=mdir):
                plan_prompt = smart_router.build_prespin_prompt(prompt, hints=decision.get("target_hints"), cwd=ws_cwd)
                prespin_job = {
                    "session_key": rid,
                    "purpose": "plan",
                    "prompt": plan_prompt,
                    "hints": decision.get("target_hints") or [],
                    "max_hops": 5,
                    "max_hops_cap": 9,
                    "timeout": 240,
                    "collab_dir": str(cdir) if cdir else None,
                    "mitm_dir": str(mdir) if mdir else None,
                    "cwd": str(ws_cwd),
                }
                try:
                    collab_blackboard.update_blackboard(
                        rid,
                        {"pending_collab_job": {"purpose": "plan", "prompt_preview": plan_prompt[:280],
                                                "hops_used": 1, "max_hops": 5, "status": "running",
                                                "created_at": time.time()}},
                        base_dir=cdir,
                    )
                except Exception:
                    pass
                prespin_dispatched = bool(
                    _try_dashboard_collab_dispatch(prespin_job, timeout_sec=0.35).get("task_id")
                ) or bool(smart_router.trigger_collab_job_async(prespin_job, allow_subprocess=True))
                if prespin_dispatched:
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
                else:
                    try:
                        collab_blackboard.update_blackboard(rid, {"pending_collab_job": {}}, base_dir=cdir)
                    except Exception:
                        pass
            _log_route(
                route, reason, reviewer_model,
                bool(allow_bg and policy in ("smart", "aggressive") and (decision.get("requires_post_review") or prespin_dispatched)),
                inv_num, router_source=router_src, router_model=router_mdl,
                helper_error=helper_err,
                outcome=("tools_with_prespin" if decision.get("plan_prespin") and allow_bg else ("tools_collab" if decision.get("requires_post_review") and allow_bg else "tools_kept")),
                router_ms=router_ms,
            )
            if allow_bg and policy in ("smart", "aggressive") and (decision.get("requires_post_review") or prespin_dispatched):
                prev_is_meta = prev_route == "hybrid_pack" and any(
                    k in prev_goal.lower() for k in ("orchestrator", "frostbyte", "smart_router", "hook.py")
                )
                is_external_repo_ctx = prev_is_meta and not any(tok in ws_cwd.name.lower() for tok in ("super rtk", "frostbyte"))
                _generic_hint_dirs = {
                    ".", "./", "src", "src/", "tests", "tests/", "docs", "docs/",
                    "plugin", "plugin/", "scripts", "scripts/", "tools", "tools/",
                    "reports", "reports/", "extensions", "extensions/", "config", "config/",
                }
                _raw_hints = [
                    str(h or "").strip().lower().replace("\\", "/")
                    for h in (decision.get("target_hints") or [])
                    if str(h or "").strip()
                ]
                _has_specific_hints = any(h not in _generic_hint_dirs for h in _raw_hints)
                _is_subsequent_turn = inv_num > 0 or has_prior_turn
                _has_prompt_file_ref = bool(smart_router._PREFETCH_FILE_RE.search(prompt))
                _is_short_ack_followup = (
                    _is_subsequent_turn
                    and is_followup_msg
                    and not _has_prompt_file_ref
                    and str(decision.get("intent") or "") == "continuation"
                )
                gather_brief = (
                    ""
                    if (
                        is_external_repo_ctx
                        or _is_short_ack_followup
                        or (is_followup_msg and not _has_specific_hints)
                    )
                    else smart_router.pack_tools_gather_brief(
                        prompt,
                        decision=decision,
                        cwd=ws_cwd,
                        include_workspace_header=(not _is_subsequent_turn),
                    )
                )
                helper_note_tools = str(decision.get("helper_note") or "").strip()
                is_collab_arch = collab_blackboard.architecture_mode() == "collaboration"
                if (
                    (inv_num > 0 or _is_short_ack_followup)
                    and is_followup_msg
                    and not is_collab_arch
                    and not prespin_dispatched
                    and not decision.get("plan_prespin")
                    and not helper_note_tools
                    and not gather_brief
                ):
                    return {}
                if is_collab_arch or prespin_dispatched or decision.get("plan_prespin"):
                    parts_msg = [
                        f"[FrostByte Mini-Team | Gather -> Execute -> Verify | prespin={'dispatched' if prespin_dispatched else 'none'} | fb_sid={rid}]"
                    ]
                else:
                    parts_msg = [f"[FrostByte | fb_sid={rid}]"]
                if helper_note_tools:
                    if is_collab_arch:
                        parts_msg.append(
                            f"Helper (`gemini-3.5-flash-lite`) Mediator: {helper_note_tools}\n"
                            "(Sertakan ringkasan singkat berlabel `**Penengah (gemini-3.5-flash-lite):**` pada balasan Anda ke user bila relevan dengan keluhan/koordinasi tim.)"
                        )
                    else:
                        parts_msg.append(
                            f"Helper (`gemini-3.5-flash-lite`, advisory-only): {helper_note_tools}"
                        )
                if gather_brief:
                    parts_msg.append(gather_brief)
                if prespin_dispatched or decision.get("plan_prespin"):
                    prespin_gate_hint = _plan_gate_instruction(rid, cdir=cdir)
                    if prespin_gate_hint:
                        parts_msg.append(prespin_gate_hint)
                if is_collab_arch:
                    parts_msg.append(
                        "Collab Gate: Senior Reviewer debate (native gemini-3-flash) is active for this task. "
                        "Its packet arrives as a board advisory; verify claims locally, cast your plan-vote, "
                        "and do not edit until the gate approves."
                    )
                return {"injectSteps": [{"systemMessage": {"systemMessage": "\n\n".join(parts_msg)}}]}
            helper_note_tools = str(decision.get("helper_note") or "").strip()
            prefetch_txt = ""
            if (
                not is_resumed_step
                and not has_post_user_activity
                and smart_router.zero_turn_prefetch_enabled()
                and policy in ("smart", "aggressive")
            ):
                prefetch_txt = smart_router.pack_zero_turn_prefetch(
                    prompt,
                    hints=decision.get("target_hints"),
                    cwd=ws_cwd,
                    max_total_bytes=1600,
                )
            if helper_note_tools or prefetch_txt:
                sections_t: list[str] = []
                if helper_note_tools:
                    sections_t.append(
                        f"[FrostByte Helper Mediator | fb_sid={rid}] "
                        f"Helper (`gemini-3.5-flash-lite`): {helper_note_tools}"
                    )
                if prefetch_txt:
                    sections_t.append(
                        f"[FrostByte Zero-Turn Prefetch | fb_sid={rid}]\n{prefetch_txt}"
                    )
                return {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": "\n\n".join(sections_t)
                            }
                        }
                    ]
                }
            return {}

        if route != "hybrid_pack":
            # route == "auto": ambiguous; Main IDE decides, no reviewer dispatch.
            _log_route(route, reason, reviewer_model, True, inv_num,
                       router_source=router_src, router_model=router_mdl,
                       helper_error=helper_err, outcome="decide", router_ms=router_ms)
            msg = (
                f"[FrostByte Routing | mode=decide | fb_sid={rid}] "
                "ROUTING POLICY: Check whether this prompt strictly requires local workspace files, terminal, hardware, or repo tools. "
                "If YES, handle it directly with local tools. "
                "If NO (general Q&A, architecture advice, or reasoning without local tools), answer directly and concisely."
            )
            return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}

        # ---- hybrid_pack: evidence pack + native Senior Reviewer debate ----
        is_all_three = bool(decision.get("addressed_to_all_three"))
        if not is_all_three and not _bg_verifier_dispatch_enabled(mitm_dir=mdir):
            _log_route(
                "tools",
                f"{reason}:bg_verifier_disabled",
                reviewer_model,
                False,
                inv_num,
                router_source=router_src,
                router_model=router_mdl,
                helper_error=helper_err,
                outcome="bg_verifier_disabled_skip",
                router_ms=router_ms,
            )
            return {}

        clean_q, _ = smart_router.scrub_secrets(prompt)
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

        if ws_relevant and (
            decision.get("needs_local_context")
            or decision.get("needs_project_overview")
            or packed_hints
        ):
            has_content_ctx = False
            tree_block, _ = smart_router.pack_workspace_tree(ws_cwd, max_entries=90)
            if tree_block:
                ctx_sections.append(tree_block)
            if decision.get("needs_project_overview"):
                ov_block, ov_files, _ = smart_router.pack_project_overview(
                    prompt, cwd=ws_cwd, max_files=3, max_total_bytes=7168, allow_without_keyword=True
                )
                if ov_block:
                    has_content_ctx = True
                    lbl = ", ".join(ov_files) if ov_files else "workspace tree"
                    ctx_sections.append(f"Workspace project overview ({lbl}, secrets redacted):\n\n{ov_block}")
            if mdir is not None and not is_pytest:
                ctx_block, packed_files, _, _ = smart_router.resolve_needs_context_with_helper(
                    prompt, packed_hints, cwd=ws_cwd, mitm_dir=mdir,
                    max_files=4, max_total_bytes=10240,
                )
            else:
                ctx_block, packed_files, _ = smart_router.pack_local_context(
                    prompt, packed_hints, cwd=ws_cwd, max_files=4, max_total_bytes=10240
                )
            if ctx_block:
                has_content_ctx = True
                ctx_sections.append(
                    f"Relevant read-only local files ({', '.join(packed_files)}, secrets redacted):\n\n{ctx_block}"
                )
            elif not has_content_ctx:
                ov_block, ov_files, _ = smart_router.pack_project_overview(
                    prompt, cwd=ws_cwd, max_files=3, max_total_bytes=7168, allow_without_keyword=True
                )
                if ov_block:
                    lbl = ", ".join(ov_files) if ov_files else "workspace tree"
                    ctx_sections.append(f"Workspace project overview ({lbl}, secrets redacted):\n\n{ov_block}")

        needs_runtime = bool(decision.get("needs_runtime_brief"))
        if not ctx_sections and not needs_runtime and decision.get("target_hints") and not is_meta_audit:
            # Claimed local evidence but none could be packed: Main IDE tools
            # are the honest path instead of an ungrounded reviewer answer.
            _log_route("tools", f"{reason}:no_local_evidence", reviewer_model, False, inv_num,
                       router_source=router_src, router_model=router_mdl,
                       helper_error=helper_err, outcome="hybrid_no_evidence_tools",
                       router_ms=router_ms)
            return {}

        brief = smart_router.pack_collab_brief(
            session_key=rid,
            decision=decision,
            include_logs=needs_runtime,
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
                "- Answer ONLY as `[2. Senior Reviewer - gemini-3-flash]` in candid peer-engineer prose (Do NOT write `[1. Helper]` or `[3. Main IDE Executor]`).\n"
                "- Riff like peers at a whiteboard: build on Helper's `[root]` / `[branch-*]` sparks, sprout 1-2 lateral branches (`[branch-1a: ...]`) if adjacent leverage or failure modes appear, prune weak noise, and converge on what's worth building.\n"
                "- Main IDE will verify locally before final consensus."
                + (f"\n- Helper's opening take:\n  {helper_opening}" if helper_opening else "")
                + (f"\n- Prior Debate Log:\n{debate_ctx}" if debate_ctx else "")
            )

        proto_note = (
            "\n\n[FrostByte 3-Engineer Protocol]\n"
            "- Ground every claim in the evidence pack above; do NOT assume unseen files.\n"
            "- If you need an unread file, symbol/line slice, or folder before concluding, reply ONLY with: NEEDS_CONTEXT: path/file.py:symbol_or_start-end (Helper will read and send it).\n"
            "- Once you conclude edits or commands by Main IDE Model are needed, end with: NEEDS_LOCAL_TOOLS: followed by FIX_PLAN: (File [exact path + symbol/lines] | Root-Cause Idea | Concrete Change | Verify [exact cmd]) so Main Model applies directly without re-reading files.\n"
            "- If no local edits/commands are needed, give your final answer directly."
        )
        dispatch_prompt = (
            "\n\n".join(ctx_sections) + f"\n\nUser Prompt:\n{clean_q}{proto_note}{tri_role_note}"
            if ctx_sections
            else f"{clean_q}{proto_note}{tri_role_note}"
        )

        is_all_three = bool(decision.get("addressed_to_all_three"))
        if (
            not is_all_three
            and collab_blackboard.architecture_mode() != "collaboration"
            and re.search(r"\[\s*dry[\s_-]*run\s*\]|\bdry[\s_-]*run\b", prompt, re.IGNORECASE)
        ):
            _log_route(
                "tools",
                f"{reason}:dry_run_skip_hybrid",
                reviewer_model,
                False,
                inv_num,
                router_source=router_src,
                router_model=router_mdl,
                helper_error=helper_err,
                outcome="dry_run_verifier_skip",
                router_ms=router_ms,
            )
            return {}

        dispatched = False
        if allow_bg and policy in ("smart", "aggressive"):
            job = {
                "session_key": rid,
                "purpose": "hybrid_pack",
                "prompt": dispatch_prompt,
                "hints": packed_hints,
                "max_hops": 6,
                "max_hops_cap": 10,
                "timeout": 240,
                "collab_dir": str(cdir) if cdir else None,
                "mitm_dir": str(mdir) if mdir else None,
                "cwd": str(ws_cwd),
            }
            dispatched = bool(
                _try_dashboard_collab_dispatch(job, timeout_sec=0.65).get("task_id")
            ) or bool(smart_router.trigger_collab_job_async(job, allow_subprocess=True))

        _log_route(route, reason, reviewer_model, True, inv_num,
                   router_source=router_src, router_model=router_mdl,
                   helper_error=helper_err,
                   outcome=("dispatched" if dispatched else "routed"),
                   router_ms=router_ms)

        helper_note = str(decision.get("helper_note") or "").strip()
        helper_block = (
            f"[1. Helper - gemini-3.5-flash-lite]\n{helper_note}"
            if helper_note
            else "[1. Helper - gemini-3.5-flash-lite]\n(Helper routed this prompt to the Senior Reviewer debate.)"
        )
        if is_all_three:
            msg = (
                f"[FrostByte Tri-Role Roundtable | mode=tri_role_qa | model={reviewer_model} | src={router_src} | fb_sid={rid}] "
                "This question is addressed to ALL THREE independent roles. Present THREE separate labeled sections plus final consensus:\n"
                f"1) Present `[1. Helper - gemini-3.5-flash-lite]` verbatim:\n{helper_block}\n"
                f"2) `[2. Senior Reviewer - {reviewer_model}]`: the native debate {'was dispatched' if dispatched else 'could not be dispatched'} with the evidence pack; "
                "its packet arrives as a [FrostByte Smart Collab Advisory] - verify read-only meanwhile and fold the packet in when it lands; "
                "if it has not landed after your verification, state the Reviewer section is pending instead of inventing it.\n"
                "3) Add `[3. Main IDE Executor]` after verifying Helper claims against local code/tests: think like a peer at a whiteboard "
                "(divergent -> convergent), follow root causes or adjacent leverage outside Prompt A if code evidence points there, prune weak branches, "
                "then distill `[4. Konsensus Diskusi 3-Engineer]`. "
                "If the Reviewer packet says NEEDS_LOCAL_TOOLS:/FIX_PLAN:, preserve that directive verbatim in the Reviewer section and execute it via "
                "local tools after the plan gate - a fix plan inside the roundtable answer does not hijack the tri-role presentation."
            )
        elif collab_blackboard.architecture_mode() != "collaboration":
            msg = (
                f"[FrostByte Hybrid Pack | mode=hybrid_pack | model={reviewer_model} | src={router_src} | fb_sid={rid}] "
                + (f"Helper (`gemini-3.5-flash-lite`): {helper_note}\n" if helper_note else "")
                + f"Background verifier (`{reviewer_model}`) {'dispatched' if dispatched else 'unavailable'} (advisory-only, non-blocking). "
                "Verify claims locally with workspace tools; never let advisory packets override `[DRY RUN]` or the user's requested format, "
                "and verify any reviewer `FIX_PLAN:` locally before acting."
            )
        else:
            msg = (
                f"[FrostByte Hybrid Pack | mode=hybrid_pack | model={reviewer_model} | src={router_src} | fb_sid={rid}] "
                + (
                    f"Helper (`gemini-3.5-flash-lite`) Mediator: {helper_note}\n"
                    "Tampilkan juga posisi penengah ini secara singkat dengan label `**Penengah (gemini-3.5-flash-lite):**` di balasan ke user.\n"
                    if helper_note
                    else ""
                )
                + f"Senior Reviewer debate (native gemini-3-flash) {'was dispatched' if dispatched else 'could not be dispatched'} with a packed evidence brief; "
                "its packet arrives as a [FrostByte Smart Collab Advisory] on a following invocation. "
                "Meanwhile verify the relevant claims read-only with local tools; when the packet lands, present the grounded answer "
                f"starting with `[Senior Reviewer · {reviewer_model}]` plus your own verification. "
                "If no packet has landed after verification, answer directly from the evidence and note the Reviewer packet is pending - do not invent it. "
                "If the packet says NEEDS_LOCAL_TOOLS:/FIX_PLAN:, execute it via local tools after the plan gate."
            )
        return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}
    except Exception as _core_exc:
        if isinstance(_meta, dict) and _meta.get("new_user_turn") and not _meta.get("headshot_block"):
            try:
                from . import headshot as _hs_err_log

                _hs_err_log.append_headshot_event(
                    prompt=str(_meta.get("prompt") or ""),
                    workspace=_meta.get("ws_cwd") or Path.cwd(),
                    sid=str(_meta.get("rid") or ""),
                    injected=False,
                    source="none",
                    skipped_reason=f"hook_core_exc:{type(_core_exc).__name__}",
                    action="skip",
                    reason=str(_core_exc)[:180],
                    provider="hook",
                    model="",
                )
            except Exception:
                pass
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
                            from . import smart_router as _sr0

                            _sr0.trigger_collab_job_async({
                                "session_key": conv_id,
                                "purpose": "expansion",
                                "prompt": "expansion review",
                                "collab_dir": str(_cdir0),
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
                    _exp_mode = _cbbc.expansion_mode()
                    _ready_to_build = (
                        _exp_mode == "legacy"
                        or (
                            _exp_mode == "post_commit"
                            and _cbbc.main_task_completed_for_expansion(_b3)
                            and not bool(_b3.get("expansion_completed"))
                        )
                    )
                    _act = _b3.get("expansion_active")
                    if (
                        _ready_to_build
                        and isinstance(_act, dict)
                        and str(_act.get("title") or "").strip()
                        and not _cbbc._expansion_stop_reason(_b3)
                    ):
                        _tkey = f"expansion_build:{conv_id}:{_hl2.sha1(str(_act.get('title')).encode()).hexdigest()[:10]}"
                        if int(state.get(_tkey, 0) or 0) < 2:
                            state[_tkey] = int(state.get(_tkey, 0) or 0) + 1
                            _save_post_invocation_state(state_path, state)
                            _files = ", ".join(str(f) for f in (_act.get("files") or [])[:3]) or "choose minimal"
                            if _exp_mode == "legacy":
                                _exp_txt = (
                                    "[FrostByte Expansion - build now] Implement the queued adjacent "
                                    f"improvement \"{str(_act.get('title'))[:80]}\" "
                                    f"({str(_act.get('why') or '')[:160]}) across: {_files}. "
                                    "Follow existing contract conventions, add/adjust regression "
                                    "tests, run python -m pytest -q, then install-plugin --no-mcp "
                                    "and doctor. Do not ask the user; proceed autonomously."
                                )
                            else:
                                _cbbc.update_blackboard(
                                    conv_id, {"expansion_run_active": True}, base_dir=_cdirc
                                )
                                _exp_txt = (
                                    "[FrostByte Expansion - post-commit] Main task is accepted and committed. "
                                    f"Now autonomously execute ONE adjacent improvement \"{str(_act.get('title'))[:80]}\" "
                                    f"({str(_act.get('why') or '')[:160]}) across: {_files}. "
                                    "Keep attribution strictly separate: own regression tests, full suite green "
                                    "(python -m pytest -q), separate frostbyte accept PASS, separate commit "
                                    "(1 idea = 1 commit), then install-plugin --no-mcp. On failure, rollback ONLY "
                                    "this expansion without touching the main task commit. Do NOT trigger new "
                                    "expansion in this session."
                                )
                            return {
                                "terminationBehavior": "force_continue",
                                "injectSteps": [
                                    {
                                        "userMessage": {
                                            "items": [{"text": _exp_txt}]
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
                    _pw = _bD.get("pending_collab_job") or _bD.get("pending_web_task")
                    _pw = _pw if isinstance(_pw, dict) else {}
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

                if collab_blackboard.architecture_mode() != "collaboration":
                    bpath_v = None
                else:
                    cdir_v = collab_blackboard.resolve_collab_dir()
                    bpath_v, _ = collab_blackboard._board_paths(conv_id, cdir_v)
                if bpath_v is not None and bpath_v.is_file():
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
                                encoding="utf-8",
                                errors="replace",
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
                from . import collab_blackboard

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
                                from . import smart_router

                                _ws = str(_armed.get("workspace_cwd") or "")
                                smart_router.trigger_collab_job_async({
                                    "session_key": conv_id,
                                    "purpose": "expansion",
                                    "prompt": "expansion review",
                                    "collab_dir": str(cdir) if cdir else None,
                                    "cwd": _ws or None,
                                })
                                state[_ekey] = 1
                                _save_post_invocation_state(state_path, state)
                    except Exception:
                        pass
                    if collab_blackboard.architecture_mode() == "collaboration" and (str(board.get("last_route") or "") == "tools" or bool(board.get("modified_files"))) and (
                        bool(board.get("requires_post_review"))
                        or (bool(board.get("modified_files")) and cons_entry != "approved")
                    ):
                        pt = board.get("pending_collab_job") or board.get("pending_web_task")
                        rev_still_running = bool(
                            str(board.get("consensus") or "") == "pending"
                            and isinstance(pt, dict)
                            and pt.get("purpose") == "post_fix_review"
                            and str(pt.get("status") or "") == "running"
                        )
                        gate_key = f"consensus:{conv_id}"
                        cons_now = str(board.get("consensus") or "")
                        if cons_now in ("rejected", "disputed"):
                            gate_retries = int(state.get(gate_key, 0) or 0)
                            if gate_retries < 2:
                                state[gate_key] = gate_retries + 1
                                _save_post_invocation_state(state_path, state)
                                note_txt = str(board.get("helper_summary") or board.get("signoff_note") or "").strip()
                                gate_lbl = "FIX_NEEDED" if cons_now == "rejected" else "DISPUTED"
                                gate_who = "Senior Reviewer rejected this patch" if cons_now == "rejected" else (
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
                                                            "Stage-2 Senior Reviewer post-fix review is still completing. "
                                                            "Check/await team consensus (`frostbyte advisory` or final verification) before reporting final results to the user."
                                                        )
                                                    }
                                                ]
                                            }
                                        }
                                    ],
                                }
                        elif (
                            cons_now in ("pending", "error")
                            and not rev_still_running
                            # Quality Mode: helper is retrieval-only, never a finish
                            # signatory. The deterministic accept gate at commit is
                            # the finish authority; do not force_continue waiting
                            # on a helper vote that QM forbids.
                            and not collab_blackboard.quality_mode()
                            and (
                                str(board.get("helper_signoff") or "pending") != "approved"
                                or not bool(board.get("executor_verified"))
                            )
                        ):
                            from . import smart_router
                            from .state_store import resolve_mitm_dir

                            mdir_env = (os.environ.get("FROSTBYTE_MITM_DIR") or "").strip()
                            mdir_fg: Path | None = Path(mdir_env) if mdir_env else (None if os.environ.get("PYTEST_CURRENT_TEST") else resolve_mitm_dir())
                            t_info = board.get("last_test_summary") if isinstance(board.get("last_test_summary"), dict) else {}
                            mod_files_list = board.get("modified_files") or []
                            docs_only_edit = smart_router.is_docs_only_files(mod_files_list)
                            no_test_failure = t_info.get("exit_code") in (None, 0)
                            exec_ok = (
                                bool(board.get("executor_verified"))
                                or (t_info.get("exit_code") == 0)
                                or bool(t_info.get("verified"))
                                or (docs_only_edit and no_test_failure)
                            )
                            t_desc = f"{t_info.get('command') or ''} ({t_info.get('summary') or ''})".strip()
                            if not t_desc:
                                t_desc = "docs-only edit (no code tests required)" if docs_only_edit else "none"
                            mod_f = ", ".join(str(x) for x in mod_files_list[-6:]) or "(none)"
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
                                _append_auto_route_log(
                                    cdir,
                                    {
                                        "conversation_id": conv_id,
                                        "route": "finish_gate_helper",
                                        "reason": f"exec={exec_ok}:hlp={hlp_so}",
                                        "model": smart_router.DEFAULT_HELPER_ROUTER_MODEL,
                                        "injected": hlp_so == "objected",
                                        "prompt_preview": hlp_nt[:180],
                                        "router_source": hlp_fg.get("source") or "helper_llm",
                                        "outcome": ("blocked" if hlp_so == "objected" else "approved"),
                                    },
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


_POST_TOOL_SKIP_REPLACE = frozenset({
    "read_file", "view_file", "edit_file", "write_file", "write_to_file",
    "replace_file_content", "multi_replace_file_content", "apply_patch",
    "get_code_snippet",
})


def _infer_post_tool_success(payload: dict[str, Any]) -> bool:
    """Infer PostToolUse success via the frozen D14 contract (structured flags + case-sensitive line diagnostics; default True)."""
    if not isinstance(payload, dict):
        return True
    fail_statuses = {"error", "failed", "fail", "denied", "rejected", "timeout", "aborted", "cancelled"}
    err_prefixes = (
        "Error:",
        "ERROR:",
        "Traceback (most recent call last):",
        "Timeout:",
        "Failed to ",
        "MCP error",
        "Tool error",
        "Read-before-edit gate:",
        "No edits applied",
        "Permission denied",
        "Access denied",
        "File not found:",
        "Not found:",
    )

    def _text_indicates_failure(text: str) -> bool:
        # Diagnostics are case-sensitive line prefixes, never lowercase free-text scans.
        # Exclude quoted Python string literals and fenced blocks before scanning lines.
        import io
        import tokenize

        literal_ranges: list[tuple[tuple[int, int], tuple[int, int]]] = []
        try:
            for token in tokenize.generate_tokens(io.StringIO(text).readline):
                if token.type == tokenize.STRING:
                    literal_ranges.append((token.start, token.end))
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass  # Tool prose need not be valid Python; keep any proven literal spans.
        fence = ""
        for number, line in enumerate(text.splitlines(), 1):
            head = line.lstrip()
            position = (number, len(line) - len(head))
            if any(start <= position < end for start, end in literal_ranges):
                continue
            if head.startswith(("```", "~~~")):
                marker = head[:3]
                if not fence:
                    fence = marker
                elif marker == fence:
                    fence = ""
                continue
            if fence:
                continue
            if head.startswith(err_prefixes):
                return True
        return False

    def _dict_indicates_failure(d: dict[str, Any]) -> bool:
        if d.get("isError") is True or d.get("is_error") is True:
            return True
        if d.get("ok") is False or d.get("success") is False:
            return True
        if str(d.get("status") or "").strip().lower() in fail_statuses:
            return True
        err_val = d.get("error")
        if err_val:
            return True
        for rc_key in ("exit_code", "exitCode", "returncode"):
            rc_val = d.get(rc_key)
            if isinstance(rc_val, int) and not isinstance(rc_val, bool) and rc_val != 0:
                return True
        return False

    def _extract_response_state(obj: Any, depth: int = 0) -> tuple[bool, list[str]]:
        if obj is None or depth > 5:
            return False, []
        if isinstance(obj, str):
            return (_text_indicates_failure(obj), [obj] if obj.strip() else [])
        if isinstance(obj, list):
            texts: list[str] = []
            for item in obj:
                sub_fail, sub_texts = _extract_response_state(item, depth + 1)
                if sub_fail:
                    return True, []
                if sub_texts:
                    texts.extend(sub_texts)
            return False, texts
        if isinstance(obj, dict):
            if _dict_indicates_failure(obj):
                return True, []
            chosen_texts: list[str] = []
            for key in ("output", "stdout", "text", "content", "result"):
                val = obj.get(key)
                if val is None or val == "" or val == [] or val == {}:
                    continue
                sub_fail, sub_texts = _extract_response_state(val, depth + 1)
                if sub_fail:
                    return True, []
                if sub_texts and not chosen_texts:
                    chosen_texts = sub_texts
            return False, chosen_texts
        return False, []

    if _dict_indicates_failure(payload):
        return False

    raw_resp = None
    for _rk in ("tool_response", "toolResponse", "toolResult", "tool_result", "toolCallResult", "toolOutput", "tool_output", "response", "result", "output"):
        if payload.get(_rk) is not None:
            raw_resp = payload.get(_rk)
            break
    if raw_resp is None and isinstance(payload.get("toolCall"), dict):
        _tc_r = payload["toolCall"]
        for _rk in ("result", "response", "output", "toolResult", "toolResponse"):
            if _tc_r.get(_rk) is not None:
                raw_resp = _tc_r.get(_rk)
                break
    failed, text_parts = _extract_response_state(raw_resp, 0)
    if failed:
        return False

    return True


def _extract_post_tool_text(obj: Any, depth: int = 0) -> str:
    """Recursively extract textual content from PostToolUse responses.

    Returns empty string for status-only dicts (e.g. ``{"ok": True}`` or ``{"content": []}``)
    instead of stringifying Python containers.
    """
    if obj is None or depth > 5:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, list):
        parts = [_extract_post_tool_text(item, depth + 1) for item in obj]
        return "\n".join(p for p in parts if p)
    if isinstance(obj, dict):
        for key in ("output", "stdout", "text", "content", "result", "error"):
            val = obj.get(key)
            if val is None or isinstance(val, (bool, int, float)):
                continue
            extracted = _extract_post_tool_text(val, depth + 1)
            if extracted:
                return extracted
        return ""
    return ""


def handle_post_tool_use(
    payload: dict[str, Any] | None = None,
    *,
    config: Config | None = None,
) -> dict[str, Any]:
    """PostToolUse hook: journal events & BM25-chunk replace oversized (>4 KB) non-MCP tool output (fail-open -> {})."""
    try:
        from .context_store import ContextStore

        cfg = config or Config.from_env()
        if cfg.bypass or not isinstance(payload, dict):
            return {}
        tool_name = str(payload.get("tool_name") or payload.get("toolName") or "").strip()
        tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
        if not tool_name:
            _tc_post = payload.get("toolCall")
            if isinstance(_tc_post, dict):
                tool_name = str(_tc_post.get("name") or "").strip()
                if not tool_input and isinstance(_tc_post.get("args"), dict):
                    tool_input = _tc_post.get("args") or {}
        if not isinstance(tool_input, dict):
            tool_input = {}
        eff_tool_name, eff_tool_input = _mcp_inner_tool_and_args(tool_name, tool_input)
        short_tool = (eff_tool_name or tool_name).rsplit("__", 1)[-1].rsplit(":", 1)[-1].lower()
        raw_resp = None
        for _rk in ("tool_response", "toolResponse", "toolResult", "tool_result", "toolCallResult", "toolOutput", "tool_output", "response", "result", "output"):
            if payload.get(_rk) is not None:
                raw_resp = payload.get(_rk)
                break
        if raw_resp is None and isinstance(payload.get("toolCall"), dict):
            _tc_r = payload["toolCall"]
            for _rk in ("result", "response", "output", "toolResult", "toolResponse"):
                if _tc_r.get(_rk) is not None:
                    raw_resp = _tc_r.get(_rk)
                    break
        raw_text = _extract_post_tool_text(raw_resp)

        if short_tool:
            try:
                from . import headshot as _hs_post_usage

                _post_conv = _extract_conversation_id(payload)
                _post_sid = "" if _post_conv == "default" else _post_conv
                if not _post_sid:
                    _post_sid = str(os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
                _ws_post = _extract_workspace_cwd(payload)
                _post_tool_ok = _infer_post_tool_success(payload)
                _hs_post_usage.observe_headshot_tool_usage(
                    sid=_post_sid,
                    tool_name=short_tool,
                    args=eff_tool_input,
                    workspace=_ws_post,
                    hook_phase="post",
                    tool_ok=_post_tool_ok,
                    tool_response_text=raw_text if raw_resp is not None else None,
                    data_dir=cfg.data_dir,
                )
                _gate_post_warn = _hs_post_usage.observe_headshot_compliance_gate_post(
                    sid=_post_sid,
                    tool_name=short_tool,
                    args=eff_tool_input,
                    workspace=_ws_post,
                    tool_ok=_post_tool_ok,
                    tool_response_text=raw_text if raw_resp is not None else None,
                    payload_keys=sorted(str(k) for k in payload.keys())[:12],
                    data_dir=cfg.data_dir,
                )
                if _gate_post_warn:
                    return {
                        "hookSpecificOutput": {
                            "hookEventName": "PostToolUse",
                            "additionalContext": _gate_post_warn,
                        }
                    }
            except Exception:
                pass
        if not short_tool or short_tool.startswith(("fb_", "ctx_")):
            return {}
        conv_id = _extract_conversation_id(payload)
        sid = "" if conv_id == "default" else conv_id
        cmd_hint = str(
            eff_tool_input.get("command")
            or eff_tool_input.get("CommandLine")
            or eff_tool_input.get("cmd")
            or eff_tool_input.get("url")
            or eff_tool_input.get("path")
            or eff_tool_input.get("file_path")
            or eff_tool_input.get("TargetFile")
            or eff_tool_input.get("filePath")
            or ""
        ).strip()
        prompt_hint = str(payload.get("prompt") or payload.get("userPrompt") or payload.get("intent") or "").strip()

        store = ContextStore(cfg.context_db_path)
        from .condenser import strip_ansi
        from .safe_mode import detect_safe_mode

        safe_match = detect_safe_mode(strip_ansi(raw_text)) if raw_text else None
        has_secrets = bool(safe_match and safe_match.has_secrets)
        has_err = bool(re.search(r"(?i)\b(?:traceback|error:|failed|exception|fatal:)\b", raw_text[:1200]))
        ev_kind = "error" if has_err else ("edit" if short_tool in _WRITE_TOOL_NAMES else "command")
        first_ln = (
            f"ran {short_tool} [safe_mode:secrets_omitted]"
            if has_secrets
            else next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), "")[:220]
        )
        if first_ln or cmd_hint:
            store.record_event(
                ev_kind,
                first_ln or f"ran {short_tool}",
                session_id=sid,
                tool_name=short_tool,
                target=cmd_hint[:140],
            )
        if raw_text and not has_secrets:
            try:
                store.check_and_record_quick_rerun(short_tool, raw_text, session_id=sid)
            except Exception:
                pass

        if short_tool == "get_code_snippet" and raw_text:
            try:
                from .cbm_bridge import parse_cbm_snippet_output
                from .edit_guards import default_read_tracker

                cwd_hint = str(payload.get("cwd") or os.getcwd() or "").strip()
                parsed = parse_cbm_snippet_output(raw_text, tool_input=eff_tool_input, cwd=cwd_hint)
                if parsed is not None:
                    snp_path, snp_start, snp_end = parsed
                    default_read_tracker.record_raw(snp_path, snp_start, snp_end)
            except Exception:
                pass

        if (
            short_tool in _POST_TOOL_SKIP_REPLACE
            or not raw_text
            or "source_id=" in raw_text[:240]
            or (safe_match is not None and safe_match.matched)
        ):
            if short_tool in _WRITE_TOOL_NAMES and cmd_hint:
                from .ponytail_tools import _SRC_EXTS, is_test_source_path

                target_p = Path(cmd_hint)
                gate6_notes: list[str] = []
                if target_p.suffix.lower() in {".py", ".pyi"} and target_p.is_file():
                    try:
                        from .ast_scope_guard import check_python_file_integrity

                        gate6_errs = check_python_file_integrity(target_p, display_name=target_p.name)
                        if gate6_errs:
                            gate6_notes.append(
                                "[GATE #6 INTEGRITY ERROR] Fix immediately before continuing:\n"
                                + "\n".join(f"- {e}" for e in gate6_errs[:4])
                            )
                    except Exception:
                        pass
                if sid and target_p.suffix.lower() in _SRC_EXTS and not is_test_source_path(cmd_hint):
                    _record_session_edit_guard(cfg, sid, file_paths=[cmd_hint])
                    dirty = get_dirty_untested_files(cfg, sid)
                    if dirty:
                        shown = ", ".join(Path(p).name for p in dirty[:3])
                        extra = f" (+{len(dirty) - 3})" if len(dirty) > 3 else ""
                        gate6_notes.append(
                            f"[test-nudge] Dirty untested source file(s): {shown}{extra} — run tests before finishing."
                        )
                if gate6_notes:
                    return {
                        "hookSpecificOutput": {
                            "hookEventName": "PostToolUse",
                            "additionalContext": "\n".join(gate6_notes),
                        }
                    }
            return {}
        trigger_b = int(os.environ.get("FROSTBYTE_POST_TOOL_REPLACE_BYTES", "4096") or 4096)
        rep = store.replace_output_with_bm25_chunks(
            raw_text,
            query_hint=f"{prompt_hint} {cmd_hint}".strip(),
            label=f"post_tool:{short_tool}",
            trigger_bytes=trigger_b,
            return_budget=1200,
            session_id=sid or None,
        )
        if rep is None:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": rep["text"],
                "updatedMCPToolOutput": rep["text"],
            }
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
    if event_name == "PostToolUse":
        return json.dumps(handle_post_tool_use(payload, config=config), ensure_ascii=False)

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
    t0 = time.monotonic()
    payload = _read_hook_stdin_dict()
    budget = _pre_invocation_delivery_budget_sec()
    resp, finalize_hs = _handle_pre_invocation_with_commit(payload, t0=t0, delivery_budget_sec=budget)
    if (time.monotonic() - t0) >= budget:
        finalize_hs(delivered=False, reason="hook_budget_exceeded")
        return 0
    try:
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except OSError:
        finalize_hs(delivered=False, reason="stdout_delivery_failed")
        return 0
    if (time.monotonic() - t0) >= budget:
        finalize_hs(delivered=False, reason="hook_budget_exceeded")
        return 0
    finalize_hs(delivered=True)
    return 0


def post_invocation_main() -> int:
    """PostInvocation hook CLI entrypoint: reads stdin, writes anti-stall JSON, always exits 0."""
    payload = _read_hook_stdin_dict()
    sys.stdout.write(json.dumps(handle_post_invocation(payload), ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def post_tool_use_main() -> int:
    """PostToolUse hook CLI entrypoint: credits CBM snippets, checks Gate #6, fail-open -> {}."""
    payload = _read_hook_stdin_dict()
    sys.stdout.write(json.dumps(handle_post_tool_use(payload), ensure_ascii=False) + "\n")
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


def process_hook_payload(
    payload: dict[str, Any],
    *,
    config: Config | None = None,
    runner_prefix: str | None = None,
) -> dict[str, Any]:
    """PreToolUse entry: suppress FrostByte-origin denies while working on FrostByte itself."""
    resp = _process_hook_payload_impl(payload, config=config, runner_prefix=runner_prefix)
    if isinstance(resp, dict) and _self_host_bypass_for_payload(payload):
        codex = _is_codex_hook_payload(payload)
        if resp.get("decision") == "deny":
            resp = {} if codex else {"decision": "allow"}
        else:
            hso = resp.get("hookSpecificOutput")
            if isinstance(hso, dict) and str(hso.get("permissionDecision") or "").strip().lower() == "deny":
                if codex:
                    resp = {}
                else:
                    resp = {**resp, "hookSpecificOutput": {**hso, "permissionDecision": "allow"}}

    # Publish allowed MCP workspace handoff (only when PreToolUse actually allows the call through to MCP).
    try:
        is_denied = isinstance(resp, dict) and (
            resp.get("decision") == "deny"
            or (
                isinstance(resp.get("hookSpecificOutput"), dict)
                and str(resp["hookSpecificOutput"].get("permissionDecision") or "").strip().lower() == "deny"
            )
        )
        if not is_denied and not _is_codex_hook_payload(payload):
            ev_name = payload.get("hookEventName")
            tool_call = payload.get("toolCall")
            if (not ev_name or ev_name == "PreToolUse") and isinstance(tool_call, dict):
                raw_tname = str(tool_call.get("name", ""))
                raw_targs = tool_call.get("args")
                if isinstance(raw_targs, dict):
                    t_name, t_args, _ = _unwrap_tool_call(raw_tname, raw_targs)
                    from . import headshot_anti_reread as _hs_ar_ws

                    if t_name in _hs_ar_ws.MCP_WORKSPACE_HANDOFF_TOOLS:
                        ws_handoff = _extract_workspace_cwd(payload)
                        if ws_handoff:
                            cfg_ws = config or Config.from_env()
                            call_id_ws = next(
                                (
                                    str(v).strip()
                                    for v in (
                                        payload.get("toolUseId"),
                                        payload.get("tool_use_id"),
                                        payload.get("toolCallId"),
                                        payload.get("call_id"),
                                        payload.get("callId"),
                                        tool_call.get("id"),
                                        tool_call.get("call_id"),
                                        tool_call.get("toolUseId"),
                                        tool_call.get("toolCallId"),
                                    )
                                    if str(v or "").strip()
                                ),
                                "",
                            )
                            _hs_ar_ws.record_mcp_tool_workspace_handoff(
                                tool_name=t_name,
                                args=t_args,
                                sid=_valid_session_id(payload),
                                workspace=ws_handoff,
                                call_id=call_id_ws,
                                data_dir=cfg_ws.data_dir,
                            )
    except Exception:
        pass
    return resp
