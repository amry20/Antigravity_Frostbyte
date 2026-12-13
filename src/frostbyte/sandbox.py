"""Code Mode sandbox executor for FrostByte (ported from context-mode).

Runs short data-processing scripts or batched shell commands in an isolated
subprocess, indexing large outputs into ContextStore so only compact results
or BM25 search hits enter the agent's context window.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from frostbyte.context_store import ContextStore
from frostbyte.safe_mode import detect_safe_mode


_STRIP_ENV_VARS = {
    "NODE_OPTIONS",
    "PYTHONSTARTUP",
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
    "BASH_ENV",
    "ENV",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "AWS_SECRET_ACCESS_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
}


def _sanitized_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _STRIP_ENV_VARS}


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=5,
            )
        else:
            import signal

            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _resolve_runner(language: str, script_path: Path) -> list[str]:
    lang = language.strip().lower()
    if lang in {"py", "python", "python3"}:
        return [sys.executable, "-I", str(script_path)]
    if lang in {"js", "javascript", "node", "mjs"}:
        node = shutil.which("node")
        if not node:
            raise RuntimeError("node executable not found on PATH")
        return [node, str(script_path)]
    if lang in {"ps", "ps1", "pwsh", "powershell"}:
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        if not pwsh:
            raise RuntimeError("powershell executable not found on PATH")
        return [pwsh, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script_path)]
    if lang in {"bash"}:
        bash = shutil.which("bash")
        if not bash:
            raise RuntimeError("bash executable not found on PATH")
        return [bash, str(script_path)]
    if lang in {"sh", "shell", "cmd"}:
        if os.name == "nt":
            pwsh = shutil.which("pwsh") or shutil.which("powershell")
            if pwsh:
                return [pwsh, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script_path)]
            return ["cmd", "/c", str(script_path)]
        return ["sh", str(script_path)]
    raise ValueError(f"Unsupported sandbox language: {language!r}")


def _script_suffix(language: str) -> str:
    lang = language.strip().lower()
    if lang in {"py", "python", "python3"}:
        return ".py"
    if lang in {"js", "javascript", "node", "mjs"}:
        return ".mjs"
    if lang in {"ps", "ps1", "pwsh", "powershell"}:
        return ".ps1"
    if lang in {"sh", "shell", "cmd"} and os.name == "nt":
        return ".ps1" if (shutil.which("pwsh") or shutil.which("powershell")) else ".bat"
    return ".sh"


@dataclass
class ExecResult:
    exit_code: int
    output: str
    raw_bytes: int
    returned_bytes: int
    elapsed_ms: int
    timed_out: bool = False
    indexed_source_id: int | None = None


def execute_code(
    language: str,
    code: str,
    *,
    timeout_ms: int = 30_000,
    cwd: Path | None = None,
    max_output_bytes: int = 8192,
    store: ContextStore | None = None,
    intent: str = "",
) -> ExecResult:
    """Execute code in a temp script with sanitized env and output capping."""
    t0 = time.monotonic()
    suffix = _script_suffix(language)
    work_dir = str(cwd) if cwd else None

    with tempfile.NamedTemporaryFile("w", suffix=suffix, encoding="utf-8", delete=False) as tf:
        tf.write(code)
        script_path = Path(tf.name)

    try:
        argv = _resolve_runner(language, script_path)
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": _sanitized_env(),
            "cwd": work_dir,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(argv, **popen_kwargs)
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=max(0.5, timeout_ms / 1000.0))
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_tree(proc)
            try:
                stdout, stderr = proc.communicate(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                for pipe in (proc.stdout, proc.stderr):
                    try:
                        if pipe is not None:
                            pipe.close()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
                stdout, stderr = "", ""

        combined = stdout or ""
        if stderr:
            combined = f"{combined}\n[stderr]\n{stderr}".strip() if combined else f"[stderr]\n{stderr}"
        if timed_out:
            combined = f"[timeout after {timeout_ms}ms]\n{combined}".strip()

        raw_bytes = len(combined.encode("utf-8", errors="replace"))
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        exit_code = -1 if timed_out else int(proc.returncode or 0)

        source_id: int | None = None
        output = combined
        if raw_bytes > max_output_bytes:
            if store is not None and not detect_safe_mode(combined).has_secrets:
                label = f"exec:{language}" + (f" ({intent[:60]})" if intent else "")
                idx = store.index_text(label, combined, source_type="auto")
                source_id = idx.source_id
            lines = combined.splitlines()
            head = "\n".join(lines[:20])
            tail = "\n".join(lines[-15:]) if len(lines) > 35 else ""
            hint = (
                f"[frostbyte: output {raw_bytes:,} B > {max_output_bytes:,} B cap; "
                f"indexed as source #{source_id}. Search: frostbyte ctx-search --source {source_id} \"<query>\"]"
                if source_id is not None
                else f"[frostbyte: output truncated {raw_bytes:,} -> {max_output_bytes:,} B]"
            )
            output = f"{head}\n...\n{tail}\n\n{hint}".strip() if tail else f"{head}\n\n{hint}".strip()
            if len(output.encode("utf-8", errors="replace")) > max_output_bytes:
                hint_block = f"\n\n{hint}"
                hint_bytes = len(hint_block.encode("utf-8", errors="replace"))
                body_budget = max(64, max_output_bytes - hint_bytes)
                raw_body = f"{head}\n...\n{tail}".strip() if tail else head
                clipped_body = raw_body.encode("utf-8", errors="replace")[:body_budget].decode("utf-8", errors="ignore").rstrip()
                output = f"{clipped_body}{hint_block}".strip()

        return ExecResult(
            exit_code=exit_code,
            output=output,
            raw_bytes=raw_bytes,
            returned_bytes=len(output.encode("utf-8", errors="replace")),
            elapsed_ms=elapsed_ms,
            timed_out=timed_out,
            indexed_source_id=source_id,
        )
    finally:
        try:
            script_path.unlink(missing_ok=True)
        except Exception:
            pass


def execute_batch(
    commands: list[str],
    queries: list[str],
    *,
    timeout_ms: int = 30_000,
    cwd: Path | None = None,
    store: ContextStore,
    max_search_bytes: int = 6000,
) -> dict[str, Any]:
    """Run commands in parallel, index outputs into ContextStore, and search."""
    if not commands:
        return {
            "commands": [],
            "hits": [],
            "rendered": "No commands provided.",
            "raw_bytes": 0,
            "returned_bytes": 0,
        }

    def run_one(cmd: str) -> dict[str, Any]:
        res = execute_code(
            "shell",
            cmd,
            timeout_ms=timeout_ms,
            cwd=cwd,
            max_output_bytes=50_000_000,
            store=None,
        )
        source_id = None
        if not detect_safe_mode(res.output).has_secrets:
            idx = store.index_text(f"batch:{cmd[:80]}", res.output, source_type="text")
            source_id = idx.source_id
        return {
            "cmd": cmd,
            "exit_code": res.exit_code,
            "elapsed_ms": res.elapsed_ms,
            "raw_bytes": res.raw_bytes,
            "source_id": source_id,
        }

    with ThreadPoolExecutor(max_workers=min(4, len(commands))) as pool:
        cmd_results = list(pool.map(run_one, commands))

    all_hits = []
    if queries:
        for cr in cmd_results:
            if cr["source_id"] is None:
                continue
            hits = store.search(
                queries,
                source_id=cr["source_id"],
                limit=4,
                max_bytes=max(1000, max_search_bytes // max(1, len(cmd_results))),
            )
            all_hits.extend(hits)

    raw_bytes = sum(c["raw_bytes"] for c in cmd_results)
    lines = ["## Batch Summary"]
    for c in cmd_results:
        src_note = f"source #{c['source_id']}" if c["source_id"] is not None else "not indexed (secret detected)"
        lines.append(
            f"- `{c['cmd']}` -> exit {c['exit_code']} ({c['raw_bytes']:,} B, {src_note})"
        )
    if all_hits:
        lines.append("\n## Search Matches")
        for h in all_hits:
            lines.append(f"### [{h.source_id}] {h.label} ({h.title})\n{h.body}")

    rendered = "\n".join(lines)
    return {
        "commands": cmd_results,
        "hits": [
            {
                "source_id": h.source_id,
                "label": h.label,
                "title": h.title,
                "snippet": h.snippet,
                "body": h.body,
            }
            for h in all_hits
        ],
        "rendered": rendered,
        "raw_bytes": raw_bytes,
        "returned_bytes": len(rendered.encode("utf-8", errors="replace")),
    }
