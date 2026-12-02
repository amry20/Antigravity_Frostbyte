"""PreToolUse stdin/stdout JSON hook protocol handler for Antigravity & Gemini CLI."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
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

_INTERACTIVE_FLAG_RE = re.compile(
    r"(?i)(?:\btail\s+.*-f\b|\bGet-Content\s+.*-Wait\b|\bdocker\s+(?:run|exec)\s+.*-[a-z]*i[a-z]*\b|\bFROSTBYTE_BYPASS\s*=\s*1\b)"
)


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


def process_hook_payload(
    payload: dict[str, Any],
    *,
    config: Config | None = None,
    runner_prefix: str | None = None,
) -> dict[str, Any]:
    """Evaluate a PreToolUse JSON payload and return a compliant hook decision."""
    cfg = config or Config.from_env()
    if cfg.bypass:
        return {"decision": "allow"}

    event_name = payload.get("hookEventName")
    if event_name and event_name != "PreToolUse":
        return {"decision": "allow"}

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {"decision": "allow"}

    tool_name = str(tool_call.get("name", ""))
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {"decision": "allow"}

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine", ""))
        if should_skip_command(cmd, args):
            return {"decision": "allow"}
        prefix = resolve_runner_prefix(runner_prefix)
        b64 = encode_command_b64(cmd)
        conv_id = str(payload.get("conversationId", "")).strip()
        sid_flag = f" --sid {conv_id}" if re.fullmatch(r"[A-Za-z0-9_-]{4,64}", conv_id) else ""
        return {
            "decision": "allow",
            "overwrite": {
                "CommandLine": f"{prefix} exec{sid_flag} --b64 {b64}",
            },
        }

    if tool_name in {"view_file", "read_file", "open_file", "sqz_read_file"} and cfg.guard_reads:
        abs_path = str(args.get("AbsolutePath") or args.get("Path") or args.get("path") or "").strip()
        start_line = args.get("StartLine") if args.get("StartLine") is not None else args.get("start_line")
        end_line = args.get("EndLine") if args.get("EndLine") is not None else args.get("end_line")
        if isinstance(start_line, int) and isinstance(end_line, int):
            if end_line - start_line + 1 <= cfg.guard_read_max_lines:
                return {"decision": "allow"}
        if tool_name == "sqz_read_file":
            limit = args.get("limit")
            if isinstance(limit, int) and 0 < limit <= cfg.guard_read_max_lines:
                return {"decision": "allow"}
        if abs_path:
            file_path = Path(abs_path)
            suffix = file_path.suffix.lower()
            if suffix in _NON_TEXT_SUFFIXES:
                return {"decision": "allow"}
            line_count = _count_file_lines_up_to(file_path, cfg.guard_read_max_lines)
            if line_count is not None and line_count > cfg.guard_read_max_lines:
                if suffix in _DATA_LOG_SUFFIXES:
                    hint = (
                        f'Run `frostbyte read "{abs_path}"` via run_command first for condensed summary/#TABLE, '
                        f'or `frostbyte read "{abs_path}" --start 1 --end 120` '
                        f"(only use StartLine/EndLine <= {cfg.guard_read_max_lines} for exact edits)."
                    )
                else:
                    hint = (
                        f'Run `frostbyte read "{abs_path}" --outline` via run_command first, '
                        f'then `frostbyte read "{abs_path}" --symbol <name>` '
                        f"(only use StartLine/EndLine <= {cfg.guard_read_max_lines} for exact edits)."
                    )
                return {
                    "decision": "deny",
                    "reason": f"File exceeds {cfg.guard_read_max_lines} lines. {hint}",
                }

    if tool_name == "write_file" and cfg.guard_writes:
        if args.get("Overwrite") and not args.get("Append") and not args.get("ArtifactMetadata"):
            target_path = str(
                args.get("Path") or args.get("AbsolutePath") or args.get("TargetFile") or args.get("path") or ""
            ).strip()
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

    if tool_name == "read_url_content" and cfg.guard_urls:
        url = str(args.get("Url", "")).strip()
        return {
            "decision": "deny",
            "reason": (
                f"Direct read_url_content blocked by frostbyte guard for `{url}`. "
                "Fetch and condense via `run_command` instead."
            ),
        }

    return {"decision": "allow"}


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

    try:
        response = process_hook_payload(payload, config=config)
    except Exception:
        response = {"decision": "allow"}
    return json.dumps(response, ensure_ascii=False)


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
