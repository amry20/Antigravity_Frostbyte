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
import threading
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
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV_VARS}
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


class _WinJobObject:
    """Windows Job Object with KILL_ON_JOB_CLOSE to prevent orphan grandchildren."""

    def __init__(self) -> None:
        self._handle: int = 0
        self._kernel32: Any = None
        self._assigned: bool = False
        if os.name != "nt":
            return
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            kernel32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            kernel32.SetInformationJobObject.restype = ctypes.c_int
            kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            kernel32.AssignProcessToJobObject.restype = ctypes.c_int
            kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.TerminateJobObject.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
            info.BasicLimitInformation.LimitFlags = 0x2000
            # JobObjectExtendedLimitInformation = 9
            ok = kernel32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info))
            if not ok:
                kernel32.CloseHandle(handle)
                return
            self._handle = int(handle)
            self._kernel32 = kernel32
        except Exception:
            self._handle = 0
            self._kernel32 = None

    def assign(self, proc: subprocess.Popen[Any]) -> bool:
        if not self._handle or self._kernel32 is None:
            return False
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle:
            return False
        try:
            ok = bool(self._kernel32.AssignProcessToJobObject(self._handle, int(proc_handle)))
            if ok:
                self._assigned = True
            return ok
        except Exception:
            return False

    def terminate(self) -> bool:
        if not self._handle or self._kernel32 is None:
            return False
        terminated = False
        try:
            terminated = bool(self._kernel32.TerminateJobObject(self._handle, 1)) and self._assigned
        except Exception:
            terminated = False
        self.close()
        return terminated

    def close(self) -> None:
        if not self._handle or self._kernel32 is None:
            return
        handle = self._handle
        self._handle = 0
        self._assigned = False
        try:
            self._kernel32.CloseHandle(handle)
        except Exception:
            pass


def _kill_process_tree(proc: subprocess.Popen[Any], job: _WinJobObject | None = None) -> None:
    if job is not None and job.terminate():
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        return
    try:
        if os.name == "nt":
            if proc.poll() is None:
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


def _drain_pipe_bounded(
    pipe: Any,
    chunks: list[bytes],
    max_bytes: int,
    truncated: list[bool],
) -> None:
    """Read binary pipe until EOF, retaining at most ``max_bytes`` in memory."""
    kept = 0
    try:
        while True:
            data = pipe.read(65536)
            if not data:
                break
            if kept < max_bytes:
                rem = max_bytes - kept
                if len(data) <= rem:
                    chunks.append(data)
                    kept += len(data)
                else:
                    chunks.append(data[:rem])
                    kept += rem
                    truncated[0] = True
            else:
                truncated[0] = True
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def run_bounded_subprocess(
    cmd: list[str] | str,
    *,
    shell: bool = False,
    timeout_s: float = 30.0,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    max_capture_bytes: int = 2_000_000,
) -> tuple[int, str, str, bool, bool]:
    """Run a subprocess with strict timeout, bounded pipe capture, and full tree kill."""
    popen_kwargs: dict[str, Any] = {
        "shell": shell,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": cwd,
    }
    if env is not None:
        popen_kwargs["env"] = env
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    job = _WinJobObject()
    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except Exception:
        job.close()
        raise
    job.assign(proc)

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_trunc = [False]
    err_trunc = [False]
    cap = max(4096, int(max_capture_bytes))

    t_out = threading.Thread(
        target=_drain_pipe_bounded,
        args=(proc.stdout, out_chunks, cap, out_trunc),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_pipe_bounded,
        args=(proc.stderr, err_chunks, cap, err_trunc),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        try:
            proc.wait(timeout=max(0.1, float(timeout_s)))
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_tree(proc, job)
            try:
                proc.wait(timeout=0.5)
            except Exception:
                pass

        join_budget = 0.25 if not timed_out else 0.35
        t_out.join(timeout=join_budget)
        t_err.join(timeout=join_budget)

        # If a detached grandchild kept stdout/stderr open after parent exit, kill the tree
        # and close pipe handles so we never hang waiting for EOF.
        if t_out.is_alive() or t_err.is_alive():
            _kill_process_tree(proc, job)
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe is not None:
                        pipe.close()
                except Exception:
                    pass
            t_out.join(timeout=0.25)
            t_err.join(timeout=0.25)
    finally:
        job.close()

    stdout = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr = b"".join(err_chunks).decode("utf-8", errors="replace")
    exit_code = -1 if timed_out else int(proc.returncode or 0)
    return exit_code, stdout, stderr, timed_out, (out_trunc[0] or err_trunc[0])


def _resolve_runner(language: str, script_path: Path) -> list[str]:
    lang = language.strip().lower()
    if lang in {"py", "python", "python3"}:
        return [sys.executable, "-I", "-X", "utf8", str(script_path)]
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
        capture_cap = max(max_output_bytes, 2_000_000)
        exit_code, stdout, stderr, timed_out, pipe_truncated = run_bounded_subprocess(
            argv,
            shell=False,
            timeout_s=max(0.5, timeout_ms / 1000.0),
            cwd=work_dir,
            env=_sanitized_env(),
            max_capture_bytes=capture_cap,
        )

        combined = stdout or ""
        if stderr:
            combined = f"{combined}\n[stderr]\n{stderr}".strip() if combined else f"[stderr]\n{stderr}"
        if pipe_truncated:
            combined = f"{combined}\n[frostbyte: subprocess pipe capture capped at {capture_cap:,} B]".strip()
        if timed_out:
            combined = f"[timeout after {timeout_ms}ms]\n{combined}".strip()

        raw_bytes = len(combined.encode("utf-8", errors="replace"))
        elapsed_ms = int((time.monotonic() - t0) * 1000)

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
    batch_timeout_ms: int | None = None,
    cwd: Path | None = None,
    store: ContextStore,
    max_search_bytes: int = 6000,
    max_commands: int = 20,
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

    cap_cmds = max(1, int(max_commands))
    omitted_cmds = max(0, len(commands) - cap_cmds)
    active_commands = list(commands[:cap_cmds])
    total_ms = (
        int(batch_timeout_ms)
        if batch_timeout_ms is not None
        else min(max(int(timeout_ms) * 2, 60_000), 300_000)
    )
    deadline = time.monotonic() + max(0.5, total_ms / 1000.0)

    def run_one(cmd: str) -> dict[str, Any]:
        rem_ms = int((deadline - time.monotonic()) * 1000)
        if rem_ms <= 0:
            return {
                "cmd": cmd,
                "exit_code": -1,
                "elapsed_ms": 0,
                "raw_bytes": 0,
                "source_id": None,
                "note": "skipped (batch timeout exceeded)",
            }
        eff_timeout_ms = min(int(timeout_ms), max(500, rem_ms))
        try:
            res = execute_code(
                "shell",
                cmd,
                timeout_ms=eff_timeout_ms,
                cwd=cwd,
                max_output_bytes=2_000_000,
                store=None,
            )
        except Exception as exc:
            return {
                "cmd": cmd,
                "exit_code": -1,
                "elapsed_ms": 0,
                "raw_bytes": 0,
                "source_id": None,
                "note": f"exec error: {exc}",
            }
        source_id = None
        note = ""
        if detect_safe_mode(res.output).has_secrets:
            note = "not indexed (secret detected)"
        else:
            try:
                idx = store.index_text(f"batch:{cmd[:80]}", res.output, source_type="text")
                source_id = idx.source_id
            except Exception as exc:
                note = f"index failed: {exc}"
        return {
            "cmd": cmd,
            "exit_code": res.exit_code,
            "elapsed_ms": res.elapsed_ms,
            "raw_bytes": res.raw_bytes,
            "source_id": source_id,
            "note": note,
        }

    with ThreadPoolExecutor(max_workers=min(4, len(active_commands))) as pool:
        cmd_results = list(pool.map(run_one, active_commands))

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
        if c["source_id"] is not None:
            src_note = f"source #{c['source_id']}"
        else:
            src_note = c.get("note") or "not indexed (secret detected)"
        lines.append(
            f"- `{c['cmd']}` -> exit {c['exit_code']} ({c['raw_bytes']:,} B, {src_note})"
        )
    if omitted_cmds:
        lines.append(f"- [frostbyte: omitted {omitted_cmds} extra command(s) beyond {cap_cmds} limit]")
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
