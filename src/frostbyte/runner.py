"""Subprocess runner with cache, condenser, and ledger integration for frostbyte."""

from __future__ import annotations

import base64
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from .cache import CommandCache
from .condenser import strip_clixml
from .config import Config
from .context_store import ContextStore, archive_recovery_hint
from .ledger import SavingsLedger
from .llm_condenser import condense_with_optional_llm
from .safe_mode import detect_safe_mode
from .symbol_reader import extract_symbol, format_outline
from .thrash_guard import append_nudge_within_budget, check_thrash, output_digest

_LISTING_CMD_RE = re.compile(
    r"^\s*(?:Get-ChildItem|gci|ls|dir|tree|find|git\s+(?:status|ls-files|branch|tag)|rg\s+--files)\b",
    re.IGNORECASE,
)
_DIFF_CMD_RE = re.compile(
    r"^\s*git\s+(?:diff|show|log\s+(?:-\S+\s+)*(?:-p|--patch|--stat)|whatchanged)\b",
    re.IGNORECASE,
)
_TABLE_REPORT_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:"
    r"idf\.py\s+size(?:-(?:components|files))?\b"
    r"|esptool(?:\.py)?\b"
    r"|(?:arm-none-eabi|xtensa-\S+|riscv\d+-\S+)-(?:size|objdump|readelf|nm)\b"
    r"|(?:size|objdump|readelf|nm|df|du)\b"
    r"|(?:Get-Item|gi|Measure-Object|Format-Table|ft)\b"
    r")",
    re.IGNORECASE,
)

_BOX_DRAWING_TABLE = str.maketrans(
    {
        "\u2500": "-",  # ─
        "\u2501": "-",  # ━
        "\u2550": "=",  # ═
        "\u2504": "-",  # ┄
        "\u2505": "-",  # ┅
        "\u2508": "-",  # ┈
        "\u2509": "-",  # ┉
        "\u2502": "|",  # │
        "\u2503": "|",  # ┃
        "\u2551": "|",  # ║
        "\u2506": "|",  # ┆
        "\u2507": "|",  # ┇
        "\u250a": "|",  # ┊
        "\u250b": "|",  # ┋
        "\u250c": "+",  # ┌
        "\u2510": "+",  # ┐
        "\u2514": "+",  # └
        "\u2518": "+",  # ┘
        "\u251c": "+",  # ├
        "\u2524": "+",  # ┤
        "\u252c": "+",  # ┬
        "\u2534": "+",  # ┴
        "\u253c": "+",  # ┼
        "\u2554": "+",  # ╔
        "\u2557": "+",  # ╗
        "\u255a": "+",  # ╚
        "\u255d": "+",  # ╝
        "\u2560": "+",  # ╠
        "\u2563": "+",  # ╣
        "\u2566": "+",  # ╦
        "\u2569": "+",  # ╩
        "\u256c": "+",  # ╬
        "\u255e": "+",  # ╞
        "\u2561": "+",  # ╡
        "\u2564": "+",  # ╤
        "\u2567": "+",  # ╧
        "\u256a": "+",  # ╪
        "\u255f": "+",  # ╟
        "\u2562": "+",  # ╢
        "\u2565": "+",  # ╥
        "\u2568": "+",  # ╨
        "\u256b": "+",  # ╫
        "\u256d": "+",  # ╭
        "\u256e": "+",  # ╮
        "\u256f": "+",  # ╯
        "\u2570": "+",  # ╰
    }
)
_BOX_DRAWING_RE = re.compile(r"[\u2500-\u257f]")
_TABULAR_HEADER_RE = re.compile(
    r"(?:Total sizes:|Used static DRAM|Per-archive contributions|Archive File\s+\||Component Name\s+\|)",
    re.IGNORECASE,
)


def _normalize_box_drawing_ascii(text: str) -> str:
    """Translate Unicode box-drawing chars to ASCII so Windows CP437 shells never emit mojibake (e.g. Γöé)."""
    if not text or not _BOX_DRAWING_RE.search(text):
        return text
    return text.translate(_BOX_DRAWING_TABLE)


def _looks_like_tabular_output(text: str) -> bool:
    """Detect structured CLI tables (e.g. idf.py size-components, Format-Table) that need a larger cap."""
    if not text:
        return False
    if _TABULAR_HEADER_RE.search(text[:2000]):
        return True
    pipe_rows = 0
    for ln in text.splitlines()[:80]:
        if ln.count("|") >= 2:
            pipe_rows += 1
            if pipe_rows >= 5:
                return True
    return False


def encode_command_b64(cmd: str) -> str:
    """Encode a shell command string as ASCII-safe UTF-8 base64."""
    return base64.b64encode(cmd.encode("utf-8")).decode("ascii")


def decode_command_b64(token: str) -> str:
    """Decode a base64-encoded UTF-8 command string."""
    return base64.b64decode(token.encode("ascii"), validate=True).decode("utf-8")


_WIN_ENCODED_CMD_MAX_CHARS = 6000
_WIN_CMD_EXE_MAX_CHARS = 6000


def _build_ps_script(cmd: str) -> str:
    return (
        "$global:LASTEXITCODE = 0\n"
        "$global:__fb_ok = $true\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        "$FormatEnumerationLimit = -1\n"
        "$env:PYTHONUTF8 = '1'\n"
        "$env:PYTHONIOENCODING = 'utf-8'\n"
        "if (-not $env:COLUMNS) { $env:COLUMNS = '200' }\n"
        "try { $raw = $Host.UI.RawUI; if ($raw -and $raw.BufferSize.Width -lt 200) { $b = $raw.BufferSize; $b.Width = 200; $raw.BufferSize = $b } } catch {}\n"
        "$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
        "& {\n"
        f"{cmd}\n"
        "$global:__fb_ok = $?\n"
        "} 6>&1\n"
        "if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
        "if (-not $global:__fb_ok) { exit 1 }\n"
    )


def _cleanup_temp_script(tmp_path: Path | None) -> None:
    if tmp_path is None:
        return
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass


def _prepare_shell_argv(cmd: str, shell_mode: str = "auto") -> tuple[list[str], Path | None]:
    """Build shell argv, spilling long Windows commands to a temp script to avoid WinError 206."""
    if os.name == "nt":
        if shell_mode == "cmd":
            if len(cmd) > _WIN_CMD_EXE_MAX_CHARS:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    suffix=".cmd",
                    prefix="fb_cmd_",
                    encoding="utf-8",
                    newline="\r\n",
                    delete=False,
                ) as fh:
                    fh.write("@echo off\n")
                    fh.write(cmd)
                    fh.write("\n")
                    tmp_path = Path(fh.name)
                return ["cmd.exe", "/c", str(tmp_path)], tmp_path
            return ["cmd.exe", "/c", cmd], None
        ps_exe = (
            shutil.which("pwsh") if shell_mode == "pwsh" else None
        ) or shutil.which("powershell.exe") or "powershell.exe"
        # Keep the process policy identical for inline and file-backed commands.
        ps_args = [
            ps_exe, "-NoProfile", "-NonInteractive", "-OutputFormat", "Text",
            "-ExecutionPolicy", "RemoteSigned",
        ]
        script = _build_ps_script(cmd)
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        if len(encoded) > _WIN_ENCODED_CMD_MAX_CHARS:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".ps1",
                prefix="fb_cmd_",
                encoding="utf-8-sig",
                newline="\r\n",
                delete=False,
            ) as fh:
                fh.write(script)
                tmp_path = Path(fh.name)
            return [*ps_args, "-File", str(tmp_path)], tmp_path
        return [*ps_args, "-EncodedCommand", encoded], None

    sh_exe = shutil.which("bash") or "/bin/sh"
    if shell_mode not in {"auto", "sh", "bash"} and shutil.which(shell_mode):
        sh_exe = shutil.which(shell_mode) or sh_exe
    return [sh_exe, "-c", cmd], None


def _build_shell_argv(cmd: str, shell_mode: str = "auto") -> list[str]:
    if os.name == "nt":
        if shell_mode == "cmd":
            return ["cmd.exe", "/c", cmd]
        ps_exe = (
            shutil.which("pwsh") if shell_mode == "pwsh" else None
        ) or shutil.which("powershell.exe") or "powershell.exe"
        script = _build_ps_script(cmd)
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        return [ps_exe, "-NoProfile", "-NonInteractive", "-OutputFormat", "Text", "-EncodedCommand", encoded]

    sh_exe = shutil.which("bash") or "/bin/sh"
    if shell_mode not in {"auto", "sh", "bash"} and shutil.which(shell_mode):
        sh_exe = shutil.which(shell_mode) or sh_exe
    return [sh_exe, "-c", cmd]


_TEST_RUNNER_CMD_RE = re.compile(
    r"\b(?:pytest|py\.test|unittest|npm\s+test|npm\s+run\s+build|pnpm\s+test|yarn\s+test|vitest|jest|"
    r"cargo\s+(?:test|build|check)|go\s+test|ctest|dotnet\s+(?:test|build)|"
    r"idf\.py\s+(?:build|flash|app|bootloader)|cmake\s+--build|pio\s+run|ninja|tsc|mypy|ruff\s+check)\b",
    re.IGNORECASE,
)


def _extract_verified_test_summary(exit_code: int, raw_output: str) -> str:
    txt = str(raw_output or "")
    m = re.search(
        r"(\d+\s+(?:passed|failed|error|errors|skipped)(?:\s*,\s*\d+\s+(?:passed|failed|error|errors|skipped|xfailed|xpassed|warnings?))*)",
        txt,
        re.IGNORECASE,
    )
    if m:
        return f"exit_code={exit_code}, {m.group(1).strip()}"
    return f"exit_code={exit_code}"


def _extract_error_excerpt(exit_code: int, raw_output: str) -> str:
    if int(exit_code) == 0:
        return ""
    lines = [ln.rstrip() for ln in str(raw_output or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    picked: list[str] = []
    for idx, ln in enumerate(lines):
        if re.search(r"(?:FAILED|AssertionError|Error:|Exception:|Traceback)", ln):
            picked = lines[max(0, idx - 1) : idx + 6]
            break
    if not picked:
        picked = lines[-8:]
    return "\n".join(picked)[-550:]


_GIT_COMMIT_SEG_RE = re.compile(
    r"^\s*git(?:\s+(?:--?\S+|\S+))*\s+commit\b",
    re.IGNORECASE,
)
_COMMIT_SHA_RE = re.compile(r"\[[^\]]+\s+([0-9a-f]{7,40})\]\s", re.IGNORECASE)


def _record_main_commit_if_succeeded(
    session_id: str | None,
    cmd: str,
    exit_code: int,
    raw_output: str,
) -> None:
    sid = str(session_id or "").strip()
    if not sid or sid == "default" or int(exit_code) != 0:
        return
    txt = str(cmd or "")
    if "git" not in txt.lower() or "commit" not in txt.lower():
        return
    if not any(_GIT_COMMIT_SEG_RE.match(seg) for seg in re.split(r"(?:&&|\|\||[;\n|])", txt)):
        return
    if re.search(r"(?:^|\s)--dry-run(?:\s|$)", txt):
        return
    m = _COMMIT_SHA_RE.search(str(raw_output or ""))
    sha = m.group(1) if m else ""
    try:
        from . import collab_blackboard

        collab_blackboard.record_main_commit(sid, sha)
        collab_blackboard.maybe_arm_expansion(sid)
    except Exception:
        pass


def _record_verified_test_evidence(session_id: str | None, cmd: str, exit_code: int, raw_output: str) -> None:
    sid = str(session_id or "").strip()
    if not sid or not _TEST_RUNNER_CMD_RE.search(cmd or ""):
        return
    try:
        from . import collab_blackboard

        collab_blackboard.record_test_evidence(
            sid,
            command=cmd[:180],
            summary=_extract_verified_test_summary(exit_code, raw_output),
            exit_code=exit_code,
            error_excerpt=_extract_error_excerpt(exit_code, raw_output),
        )
    except Exception:
        pass


def execute_raw_command(
    cmd: str,
    *,
    cwd: str | None = None,
    shell_mode: str = "auto",
    timeout: float | None = None,
) -> tuple[int, str]:
    """Execute a command and return (exit_code, combined_output)."""
    argv, tmp_script = _prepare_shell_argv(cmd, shell_mode=shell_mode)
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd or None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        out = proc.stdout or ""
        if os.name == "nt":
            if (
                "#< CLIXML" in out
                or "#<CLIXML" in out
                or 'xmlns="http://schemas.microsoft.com/powershell/' in out
                or '<Objs Version="' in out
            ):
                out = strip_clixml(out)
            out = _normalize_box_drawing_ascii(out)
        return proc.returncode, out
    except subprocess.TimeoutExpired as exc:
        if isinstance(exc.stdout, bytes):
            partial = exc.stdout.decode("utf-8", errors="replace")
        elif isinstance(exc.stdout, str):
            partial = exc.stdout
        else:
            partial = ""
        timeout_msg = f"\n[frostbyte: command timed out after {timeout} seconds]\n"
        return 124, partial + timeout_msg
    finally:
        _cleanup_temp_script(tmp_script)


_DESTRUCTIVE_CMD_RE = None  # built lazily to keep import cheap


def destructive_command_reason(cmd: str) -> str:
    """Return why a command is refused as destructive, or '' if allowed.

    Shared guard for CLI entry points (accept/verify) that execute a
    caller-supplied command without going through the hook.
    """
    global _DESTRUCTIVE_CMD_RE
    if _DESTRUCTIVE_CMD_RE is None:
        import re as _re
        _DESTRUCTIVE_CMD_RE = _re.compile(
            r"(?i)(\brm\s+-[a-z]*r[a-z]*f|\bRemove-Item\b[^|;]*-Recurse|"
            r"\bdel\s+/[sq]|\brmdir\s+/s|\bformat\s+[a-z]:|\bmkfs\b|"
            r"\bdd\s+if=|\bgit\s+reset\s+--hard|\bgit\s+clean\s+-[a-z]*f|"
            r"\bshutdown\b|\bStop-Computer\b|\bRestart-Computer\b)")
    m = _DESTRUCTIVE_CMD_RE.search(cmd or "")
    return f"destructive command refused: {m.group(0)!r}" if m else ""


def _maybe_append_thrash_nudge(
    config: Config, *, cmd: str, output_for_hash: str, out_text: str,
    exit_code: int, session_id: str, cwd: str, raw_output_hash: str | None = None,
) -> str:
    if not config.thrash_guard_enabled:
        return out_text
    decision = check_thrash(
        db_path=config.thrash_guard_db_path, tool_name="cmd", command=cmd,
        output=output_for_hash, output_hash=raw_output_hash, exit_code=exit_code, session_id=session_id,
        cwd=cwd, threshold=config.thrash_guard_threshold,
    )
    if not decision.nudge:
        return out_text
    rendered = append_nudge_within_budget(out_text, decision.nudge)
    try:
        ContextStore(config.context_db_path).record_dna_metric(
            "thrash_guard", "applied", raw_chars=len(out_text), out_chars=len(rendered), reason=decision.kind,
        )
    except Exception:
        pass
    return rendered


def run_wrapped_command(
    cmd: str,
    *,
    config: Config,
    cwd: str | None = None,
    shell_mode: str = "auto",
    session_id: str = "",
    fresh: bool = False,
) -> tuple[int, str]:
    """Run command through cache + condenser + ledger pipeline.

    fresh=True skips the cache read: callers that must prove a command
    really ran just now (frostbyte accept) must never accept a cached
    exit code as evidence.
    """
    effective_cwd = str(Path(cwd).resolve()) if cwd else str(Path.cwd())

    if config.bypass:
        exit_code, raw_output = execute_raw_command(
            cmd, cwd=effective_cwd, shell_mode=shell_mode
        )
        _record_verified_test_evidence(session_id, cmd, exit_code, raw_output)
        _record_main_commit_if_succeeded(session_id, cmd, exit_code, raw_output)
        raw_bytes = len(raw_output.encode("utf-8"))
        SavingsLedger(config.ledger_path).record(
            cmd=cmd,
            cwd=effective_cwd,
            raw_bytes=raw_bytes,
            out_bytes=raw_bytes,
            est_tokens_saved=0,
            exit_code=exit_code,
            cached=False,
            strategy="bypass",
            session_id=session_id,
        )
        return exit_code, raw_output

    # Direct reads must see edits and renames made outside the shell runner.
    cache = None
    if not re.match(r"^\s*(?:Get-Content|cat|head|tail)(?:\s|$)", cmd, re.IGNORECASE):
        cache = CommandCache(config.cache_dir, ttl_seconds=config.cache_ttl_seconds)
    cached = cache.get(cmd, effective_cwd) if cache is not None and not fresh else None
    # Legacy entries have no raw digest. Refresh once rather than treating a
    # condensed preview as the original observation.
    if cached is not None and config.thrash_guard_enabled and not cached.raw_output_hash:
        cached = None
    if cached is not None:
        est_saved = max(0, (cached.raw_bytes - cached.out_bytes) // 4)
        SavingsLedger(config.ledger_path).record(
            cmd=cmd,
            cwd=effective_cwd,
            raw_bytes=cached.raw_bytes,
            out_bytes=cached.out_bytes,
            est_tokens_saved=est_saved,
            exit_code=cached.exit_code,
            cached=True,
            strategy=f"cache:{cached.strategy}",
            session_id=session_id,
        )
        return cached.exit_code, _maybe_append_thrash_nudge(
            config, cmd=cmd, output_for_hash=cached.output, raw_output_hash=cached.raw_output_hash, out_text=cached.output,
            exit_code=cached.exit_code, session_id=session_id, cwd=effective_cwd,
        )

    exit_code, raw_output = execute_raw_command(
        cmd, cwd=effective_cwd, shell_mode=shell_mode
    )
    _record_verified_test_evidence(session_id, cmd, exit_code, raw_output)
    _record_main_commit_if_succeeded(session_id, cmd, exit_code, raw_output)
    is_precision_cmd = bool(
        _LISTING_CMD_RE.match(cmd)
        or _DIFF_CMD_RE.match(cmd)
        or _TABLE_REPORT_CMD_RE.search(cmd)
        or _looks_like_tabular_output(raw_output)
    )
    effective_max_bytes = (
        max(config.max_bytes, 24576)
        if (is_precision_cmd and config.max_bytes >= 8192)
        else config.max_bytes
    )
    result = condense_with_optional_llm(
        raw_output,
        cmd=cmd,
        max_bytes=effective_max_bytes,
        safe_max_bytes=config.safe_max_bytes,
        llm_enabled=config.llm_enabled,
        llm_min_bytes=config.llm_min_bytes,
        llm_timeout_seconds=config.llm_timeout_seconds,
        llm_model=config.llm_model,
    )

    out_text = result.text
    out_bytes = result.out_bytes
    est_tokens_saved = result.est_tokens_saved
    if result.condensed and (result.omitted_lines > 0 or result.raw_bytes >= max(effective_max_bytes, 8192)):
        safe_check = detect_safe_mode(raw_output)
        if not safe_check.has_secrets:
            try:
                label = f"cmd:{cmd.strip()[:60]}"
                idx_res = ContextStore(config.context_db_path).index_text(label, raw_output)
                hint = (
                    f"\n[frostbyte: PARTIAL VIEW (archived in ContextStore source_id={idx_res.source_id}). "
                    f"{archive_recovery_hint(idx_res, raw_output, preview=out_text)}]"
                )
                hint_bytes = len(hint.encode("utf-8"))
                if out_bytes + hint_bytes < result.raw_bytes:
                    out_text = out_text + hint
                    out_bytes += hint_bytes
                    est_tokens_saved = max(0, (result.raw_bytes - out_bytes) // 4)
            except (OSError, sqlite3.Error, ValueError):
                pass

    digest = output_digest(raw_output) if config.thrash_guard_enabled else None
    if cache is not None and not result.strategy.startswith("safe_mode"):
        cache.put(
            cmd,
            effective_cwd,
            output=out_text,
            exit_code=exit_code,
            raw_bytes=result.raw_bytes,
            out_bytes=out_bytes,
            strategy=result.strategy,
            raw_output_hash=digest,
        )
    SavingsLedger(config.ledger_path).record(
        cmd=cmd,
        cwd=effective_cwd,
        raw_bytes=result.raw_bytes,
        out_bytes=out_bytes,
        est_tokens_saved=est_tokens_saved,
        exit_code=exit_code,
        cached=False,
        strategy=result.strategy,
        session_id=session_id,
    )
    return exit_code, _maybe_append_thrash_nudge(
        config, cmd=cmd, output_for_hash=raw_output, raw_output_hash=digest, out_text=out_text,
        exit_code=exit_code, session_id=session_id, cwd=effective_cwd,
    )


def run_bypass_command(
    cmd: str,
    *,
    cwd: str | None = None,
    shell_mode: str = "auto",
) -> int:
    """Execute command directly inheriting stdio without condensation."""
    argv, tmp_script = _prepare_shell_argv(cmd, shell_mode=shell_mode)
    try:
        proc = subprocess.run(argv, cwd=cwd or None)
        return proc.returncode
    finally:
        _cleanup_temp_script(tmp_script)


def condense_file(
    path: Path,
    *,
    config: Config,
    start_line: int | None = None,
    end_line: int | None = None,
    outline: bool = False,
    symbol: str | None = None,
    signatures_only: bool = False,
    max_bytes: int | None = None,
    session_id: str = "",
) -> tuple[int, str]:
    """Read and condense a local file, or extract its symbol outline/body."""
    if not path.is_file():
        return 1, f"frostbyte read: file not found: {path}"

    effective_max = max_bytes if max_bytes and max_bytes > 0 else config.max_bytes
    if symbol or outline:
        sym_budget = max_bytes if max_bytes and max_bytes > 0 else max(effective_max, 16384)
        if symbol:
            code, output, raw_b, out_b, cache_hit = extract_symbol(
                path,
                symbol,
                index_dir=config.symbol_index_dir,
                max_bytes=sym_budget,
                signatures_only=signatures_only,
            )
            flag = "--symbol --signatures-only" if signatures_only else "--symbol"
            kind = "symbol_sig" if signatures_only else "symbol"
        else:
            code, output, raw_b, out_b, cache_hit = format_outline(
                path,
                index_dir=config.symbol_index_dir,
                max_bytes=sym_budget,
                signatures_only=signatures_only,
            )
            flag = "--outline --signatures-only" if signatures_only else "--outline"
            kind = "outline_sig" if signatures_only else "outline"
        if code == 0:
            SavingsLedger(config.ledger_path).record(
                cmd=f"frostbyte read {path.name} {flag}",
                cwd=str(path.parent),
                raw_bytes=raw_b,
                out_bytes=out_b,
                est_tokens_saved=max(0, (raw_b - out_b) // 4),
                exit_code=0,
                cached=cache_hit,
                strategy=f"{kind}_cache" if cache_hit else f"{kind}_ast",
                session_id=session_id,
            )
        return code, output

    content = path.read_text(encoding="utf-8", errors="replace")
    if start_line is not None or end_line is not None:
        lines = content.splitlines()
        s = max(1, start_line or 1)
        e = min(len(lines), end_line or len(lines))
        slice_lines = lines[s - 1 : e]
        slice_text = "\n".join(slice_lines)
        raw_b = len(slice_text.encode("utf-8", errors="replace"))
        if not (max_bytes and max_bytes > 0):
            effective_max = max(effective_max, 32768)
        # Return explicit line-range slices verbatim (no whitespace/dedup mutation or LLM prose rewrite)
        # so exact-match edit tools always see unmodified source lines.
        if raw_b <= effective_max:
            out_text = slice_text
            strategy = "slice_verbatim"
        else:
            kept: list[str] = []
            used = 0
            budget = max(128, effective_max - 120)
            for ln in slice_lines:
                ln_b = len((ln + "\n").encode("utf-8", errors="replace"))
                if kept and used + ln_b > budget:
                    break
                kept.append(ln)
                used += ln_b
            shown_e = s + len(kept) - 1 if kept else s
            out_text = "\n".join(kept) + f"\n… [frostbyte slice truncated at L{shown_e} of L{s}-L{e}; read L{shown_e + 1}-L{e} for remainder]"
            strategy = "slice_truncated"
        out_b = len(out_text.encode("utf-8", errors="replace"))
        SavingsLedger(config.ledger_path).record(
            cmd=f"frostbyte read {path.name}",
            cwd=str(path.parent),
            raw_bytes=raw_b,
            out_bytes=out_b,
            est_tokens_saved=max(0, (raw_b - out_b) // 4),
            exit_code=0,
            cached=False,
            strategy=strategy,
            session_id=session_id,
        )
        return 0, out_text
    result = condense_with_optional_llm(
        content,
        cmd=f"read {path}",
        max_bytes=effective_max,
        safe_max_bytes=config.safe_max_bytes,
        llm_enabled=config.llm_enabled,
        llm_min_bytes=config.llm_min_bytes,
        llm_timeout_seconds=config.llm_timeout_seconds,
        llm_model=config.llm_model,
    )
    SavingsLedger(config.ledger_path).record(
        cmd=f"frostbyte read {path.name}",
        cwd=str(path.parent),
        raw_bytes=result.raw_bytes,
        out_bytes=result.out_bytes,
        est_tokens_saved=result.est_tokens_saved,
        exit_code=0,
        cached=False,
        strategy=result.strategy,
        session_id=session_id,
    )
    return 0, result.text
