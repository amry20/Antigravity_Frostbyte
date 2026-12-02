"""Command-line interface for AntigravityFrostByte."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from . import __version__
from .cache import CommandCache
from .config import Config
from .dashboard import serve_dashboard
from .hook import main as hook_main
from .supervisor import run_supervisor
from .ledger import SavingsLedger, format_stats_report
from .plugin_installer import (
    default_plugin_target_dir,
    install_plugin,
    validate_plugin_dir,
)
from .runner import (
    condense_file,
    decode_command_b64,
    run_bypass_command,
    run_wrapped_command,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="frostbyte",
        description="AntigravityFrostByte: token-saving PreToolUse condenser, cache, and savings ledger.",
    )
    parser.add_argument("--version", action="version", version=f"frostbyte {__version__}")

    sub = parser.add_subparsers(dest="subcommand")

    sub.add_parser("hook", help="Run as Antigravity PreToolUse hook (stdin/stdout JSON)")

    p_exec = sub.add_parser("exec", help="Execute a command and condense its output")
    p_exec.add_argument("--b64", help="Base64-encoded UTF-8 command line")
    p_exec.add_argument("--cwd", help="Working directory override")
    p_exec.add_argument("--shell", default="auto", help="Shell mode: auto, powershell, pwsh, cmd, sh")
    p_exec.add_argument("--sid", default="", help="Session/conversation ID for ledger")
    p_exec.add_argument("cmd", nargs=argparse.REMAINDER, help="Command tokens to execute")

    p_bypass = sub.add_parser("bypass", help="Execute command directly without condensation")
    p_bypass.add_argument("--cwd", help="Working directory override")
    p_bypass.add_argument("--shell", default="auto", help="Shell mode")
    p_bypass.add_argument("cmd", nargs=argparse.REMAINDER, help="Command tokens to execute")

    p_read = sub.add_parser("read", help="Read and condense a file, or extract symbol outline/body")
    p_read.add_argument("path", help="Path to file")
    p_read.add_argument("--start", type=int, help="1-based start line")
    p_read.add_argument("--end", type=int, help="1-based end line")
    p_read_mode = p_read.add_mutually_exclusive_group()
    p_read_mode.add_argument("--outline", action="store_true", help="List AST/structural symbol outline")
    p_read_mode.add_argument("--symbol", help="Extract a single symbol by name or Class.method")
    p_read.add_argument("--max-bytes", type=int, help="Override max output bytes")
    p_read.add_argument("--sid", default="", help="Session ID for ledger")

    p_stats = sub.add_parser("stats", help="Show token savings aggregated from ledger")
    p_stats.add_argument("--top", type=int, default=10, help="Number of top commands to list")
    p_stats.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary")

    sub.add_parser("flush", help="Clear cached command outputs")

    p_install = sub.add_parser("install-plugin", help="Install frostbyte plugin to ~/.gemini/config/plugins/frostbyte")
    p_install.add_argument("--target", help="Custom plugin destination directory")

    sub.add_parser("doctor", help="Check frostbyte environment and plugin status")

    p_ui = sub.add_parser("ui", help="Launch local web UI dashboard for live monitoring")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    p_ui.add_argument("--mitm-port", type=int, default=8082, help="MITM proxy port to probe (default: 8082)")
    p_ui.add_argument("--no-open", action="store_true", help="Do not automatically open browser")

    p_serve = sub.add_parser("serve", help="Run MITM proxy + Web UI in a single window (kills children on close)")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8787, help="Web UI port (default: 8787)")
    p_serve.add_argument("--mitm-port", type=int, default=8082, help="MITM proxy port (default: 8082)")
    p_serve.add_argument("--no-open", action="store_true", help="Do not automatically open browser")
    p_serve.add_argument("--launch-ide", action="store_true", help="Launch Antigravity IDE with proxy env")
    p_serve.add_argument(
        "--kill-ide-on-exit",
        action="store_true",
        help="Also terminate launched Antigravity IDE when supervisor exits",
    )

    return parser


def _join_remainder(tokens: list[str]) -> str:
    if tokens and tokens[0] == "--":
        tokens = tokens[1:]
    return " ".join(tokens).strip()


def _force_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 so header markers (→, …) survive Windows cp1252 consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if reconf:
            try:
                reconf(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.subcommand:
        parser.print_help()
        return 0

    if args.subcommand == "hook":
        return hook_main()

    cfg = Config.from_env()

    if args.subcommand == "exec":
        cmd = decode_command_b64(args.b64) if args.b64 else _join_remainder(args.cmd)
        if not cmd:
            sys.stderr.write("frostbyte exec: no command provided\n")
            return 2
        exit_code, output = run_wrapped_command(
            cmd,
            config=cfg,
            cwd=args.cwd,
            shell_mode=args.shell,
            session_id=args.sid,
        )
        if output:
            sys.stdout.write(output)
            if not output.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
        return exit_code

    if args.subcommand == "bypass":
        cmd = _join_remainder(args.cmd)
        if not cmd:
            sys.stderr.write("frostbyte bypass: no command provided\n")
            return 2
        return run_bypass_command(cmd, cwd=args.cwd, shell_mode=args.shell)

    if args.subcommand == "read":
        exit_code, output = condense_file(
            Path(args.path),
            config=cfg,
            start_line=args.start,
            end_line=args.end,
            outline=args.outline,
            symbol=args.symbol,
            max_bytes=args.max_bytes,
            session_id=args.sid,
        )
        sys.stdout.write(output)
        if output and not output.endswith("\n"):
            sys.stdout.write("\n")
        return exit_code

    if args.subcommand == "stats":
        summary = SavingsLedger(cfg.ledger_path).summarize(top_n=args.top)
        if args.as_json:
            sys.stdout.write(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(format_stats_report(summary) + "\n")
        return 0

    if args.subcommand == "flush":
        removed = CommandCache(cfg.cache_dir, ttl_seconds=cfg.cache_ttl_seconds).flush()
        sys.stdout.write(f"frostbyte flush: removed {removed} cached entries from {cfg.cache_dir}\n")
        return 0

    if args.subcommand == "install-plugin":
        target = Path(args.target).expanduser() if args.target else None
        dest = install_plugin(target_dir=target)
        issues = validate_plugin_dir(dest)
        if issues:
            sys.stderr.write("Plugin validation errors:\n" + "\n".join(f"- {i}" for i in issues) + "\n")
            return 1
        sys.stdout.write(f"Installed frostbyte plugin to {dest}\n")
        return 0

    if args.subcommand == "doctor":
        target = default_plugin_target_dir()
        installed = target.is_dir()
        issues = validate_plugin_dir(target) if installed else ["Plugin not yet installed"]
        report = {
            "version": __version__,
            "python": sys.version.split()[0],
            "frostbyte_on_path": bool(shutil.which("frostbyte")),
            "data_dir": str(cfg.data_dir),
            "ledger_exists": cfg.ledger_path.is_file(),
            "plugin_target": str(target),
            "plugin_installed": installed,
            "plugin_issues": issues,
        }
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 0

    if args.subcommand == "ui":
        return serve_dashboard(
            cfg,
            host=args.host,
            port=args.port,
            mitm_port=args.mitm_port,
            open_browser=not args.no_open,
        )

    if args.subcommand == "serve":
        return run_supervisor(
            cfg,
            host=args.host,
            ui_port=args.port,
            mitm_port=args.mitm_port,
            open_browser=not args.no_open,
            launch_ide=args.launch_ide,
            kill_ide_on_exit=args.kill_ide_on_exit,
        )

    return 1
