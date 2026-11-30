"""Lightweight local web dashboard for monitoring AntigravityFrostByte & MITM proxy."""

from __future__ import annotations

import json
import os
import socket
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config
from .ledger import SavingsLedger
from .mitm_telemetry import is_ide_helper_turn
from .plugin_installer import default_plugin_target_dir, validate_plugin_dir


def _is_port_open(host: str, port: int, timeout: float = 0.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _read_jsonl(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        return []
    if limit is not None and len(rows) > limit:
        return rows[-limit:]
    return rows


def _read_tail_lines(path: Path, limit: int = 30) -> list[str]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return lines[-limit:]


def collect_metrics(
    config: Config,
    *,
    mitm_dir: Path | None = None,
    mitm_port: int = 8082,
) -> dict[str, Any]:
    """Collect CLI ledger, MITM proxy ledger/debug, and runtime health metrics."""
    ledger = SavingsLedger(config.ledger_path)
    cli_summary = ledger.summarize(top_n=10)
    cli_events = ledger.read_events()
    recent_cli = list(reversed(cli_events[-25:]))

    m_dir = mitm_dir or (config.data_dir / "mitm")
    mitm_events = _read_jsonl(m_dir / "ledger.jsonl")
    mitm_raw_chars = sum(int(ev.get("raw_chars", 0)) for ev in mitm_events)
    mitm_out_chars = sum(int(ev.get("out_chars", 0)) for ev in mitm_events)
    mitm_chars_saved = max(0, mitm_raw_chars - mitm_out_chars)
    mitm_tokens_saved = mitm_chars_saved // 4
    mitm_frozen_hits = sum(
        1 for ev in mitm_events if not ev.get("fresh") and not ev.get("extended")
    )
    mitm_frozen_chars_saved = sum(
        int(ev.get("prefix_saved_chars", 0))
        for ev in mitm_events
        if not ev.get("fresh") and not ev.get("extended")
    )
    mitm_rewrites = sum(
        1 for ev in mitm_events if ev.get("fresh") or ev.get("extended")
    )

    usage_events = _read_jsonl(m_dir / "usage.jsonl")
    u_turns = len(usage_events)
    u_prompt = 0
    u_cached = 0
    u_candidates = 0
    u_thoughts = 0
    u_output = 0
    u_total = 0
    u_shaped = 0
    m_turns = 0
    m_prompt = 0
    m_cached = 0
    m_candidates = 0
    m_thoughts = 0
    m_output = 0
    helper_turns = 0
    cache_drops = 0
    high_thought_turns = 0
    prev_main_cached = 0

    annotated_usage: list[dict[str, Any]] = []
    for ev in usage_events:
        pt = int(ev.get("prompt_tokens", 0))
        ct = int(ev.get("cached_tokens", 0))
        cand = int(ev.get("candidates_tokens", 0))
        th = int(ev.get("thoughts_tokens", 0))
        out_tok = int(ev.get("output_tokens", cand + th))
        tot_tok = int(ev.get("total_tokens", 0))
        shaped = bool(ev.get("budget_shaped"))
        helper = bool(
            ev.get("is_helper")
            if "is_helper" in ev
            else is_ide_helper_turn(
                int(ev.get("messages", 0)),
                str(ev.get("model", "")),
                ev.get("thinking_level_req"),
            )
        )
        cache_drop = (not helper) and prev_main_cached >= 10_000 and ct < int(prev_main_cached * 0.7)
        high_thoughts = th > max(300, cand * 2)

        u_prompt += pt
        u_cached += ct
        u_candidates += cand
        u_thoughts += th
        u_output += out_tok
        u_total += tot_tok
        if shaped:
            u_shaped += 1
        if cache_drop:
            cache_drops += 1
        if high_thoughts:
            high_thought_turns += 1

        if helper:
            helper_turns += 1
        else:
            m_turns += 1
            m_prompt += pt
            m_cached += ct
            m_candidates += cand
            m_thoughts += th
            m_output += out_tok
            if ct > 0:
                prev_main_cached = ct

        annotated_usage.append({
            **ev,
            "is_helper": helper,
            "cache_drop": cache_drop,
            "high_thoughts": high_thoughts,
        })

    shaping_cfg = {
        "adaptive_thinking": os.environ.get("FROSTBYTE_MITM_ADAPTIVE_THINKING", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "routine_thinking_level": os.environ.get("FROSTBYTE_MITM_ROUTINE_THINKING_LEVEL", "LOW").strip().upper(),
        "routine_thinking_budget": int(os.environ.get("FROSTBYTE_MITM_ROUTINE_THINKING_BUDGET", "1024")),
        "thinking_budget_cap": int(os.environ.get("FROSTBYTE_MITM_THINKING_BUDGET", "0")),
        "max_output_tokens_cap": int(os.environ.get("FROSTBYTE_MITM_MAX_OUTPUT_TOKENS", "32768")),
    }

    frozen_count = 0
    frozen_path = m_dir / "frozen_prefixes.json"
    if frozen_path.is_file():
        try:
            fdata = json.loads(frozen_path.read_text(encoding="utf-8"))
            if isinstance(fdata, dict):
                frozen_count = len(fdata)
        except (OSError, json.JSONDecodeError):
            pass

    plugin_dir = default_plugin_target_dir()
    plugin_installed = plugin_dir.is_dir()
    plugin_issues = validate_plugin_dir(plugin_dir) if plugin_installed else ["Not installed"]

    total_tokens_saved = int(cli_summary.get("total_est_tokens_saved", 0)) + mitm_tokens_saved

    return {
        "version": __version__,
        "runtime": {
            "mitm_active": _is_port_open("127.0.0.1", mitm_port),
            "mitm_port": mitm_port,
            "plugin_installed": plugin_installed,
            "plugin_healthy": plugin_installed and len(plugin_issues) == 0,
            "plugin_issues": plugin_issues,
        },
        "totals": {
            "est_tokens_saved": total_tokens_saved,
            "cli_tokens_saved": int(cli_summary.get("total_est_tokens_saved", 0)),
            "mitm_tokens_saved": mitm_tokens_saved,
        },
        "cli": {
            "summary": cli_summary,
            "recent": recent_cli,
        },
        "mitm": {
            "requests": len(mitm_events),
            "rewrites": mitm_rewrites,
            "frozen_hits": mitm_frozen_hits,
            "frozen_prefixes": frozen_count,
            "raw_chars": mitm_raw_chars,
            "out_chars": mitm_out_chars,
            "chars_saved": mitm_chars_saved,
            "frozen_chars_saved": mitm_frozen_chars_saved,
            "est_tokens_saved": mitm_tokens_saved,
            "recent": list(reversed(mitm_events[-25:])),
            "debug_tail": list(reversed(_read_tail_lines(m_dir / "debug.jsonl", limit=30))),
            "output_usage": {
                "turns": u_turns,
                "prompt_tokens": u_prompt,
                "cached_tokens": u_cached,
                "candidates_tokens": u_candidates,
                "thoughts_tokens": u_thoughts,
                "output_tokens": u_output,
                "total_tokens": u_total,
                "avg_output_per_turn": (u_output // u_turns) if u_turns else 0,
                "avg_thoughts_per_turn": (u_thoughts // u_turns) if u_turns else 0,
                "thoughts_share_pct": round((u_thoughts / u_output) * 100.0, 1) if u_output > 0 else 0.0,
                "cache_hit_pct": round((u_cached / u_prompt) * 100.0, 1) if u_prompt > 0 else 0.0,
                "budget_shaped_turns": u_shaped,
                "helper_turns": helper_turns,
                "cache_drops": cache_drops,
                "high_thought_turns": high_thought_turns,
                "main": {
                    "turns": m_turns,
                    "prompt_tokens": m_prompt,
                    "cached_tokens": m_cached,
                    "candidates_tokens": m_candidates,
                    "thoughts_tokens": m_thoughts,
                    "output_tokens": m_output,
                    "avg_output_per_turn": (m_output // m_turns) if m_turns else 0,
                    "thoughts_share_pct": round((m_thoughts / m_output) * 100.0, 1) if m_output > 0 else 0.0,
                    "cache_hit_pct": round((m_cached / m_prompt) * 100.0, 1) if m_prompt > 0 else 0.0,
                },
                "shaping_config": shaping_cfg,
                "recent": list(reversed(annotated_usage[-40:])),
            },
        },
    }


_DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>AntigravityFrostByte Monitor</title>
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=Fira+Code:wght@400;500;600;700&family=Fira+Sans:wght@400;500;600;700&display=swap" rel="stylesheet" />
<style>
  :root {
    color-scheme: dark;
    --bg: #090d16;
    --bg-topbar: rgba(9, 13, 22, 0.88);
    --surface: #0f1523;
    --surface-2: #151e30;
    --surface-hover: rgba(148, 163, 184, 0.06);
    --surface-inset: #0b101b;
    --border: rgba(148, 163, 184, 0.14);
    --border-strong: rgba(148, 163, 184, 0.26);
    --text: #f1f5f9;
    --text-2: #cbd5e1;
    --muted: #8b9bb4;
    --accent: #38bdf8;
    --accent-soft: rgba(56, 189, 248, 0.12);
    --green: #22c55e;
    --green-soft: rgba(34, 197, 94, 0.12);
    --purple: #a78bfa;
    --purple-soft: rgba(167, 139, 250, 0.12);
    --amber: #f59e0b;
    --amber-soft: rgba(245, 158, 11, 0.12);
    --red: #ef4444;
    --red-soft: rgba(239, 68, 68, 0.12);
    --grid-line: rgba(148, 163, 184, 0.10);
    --ring: rgba(56, 189, 248, 0.45);
    --radius: 10px;
    --radius-sm: 7px;
    --sans: 'Fira Sans', system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    --mono: 'Fira Code', ui-monospace, 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
  }

  [data-theme="light"] {
    color-scheme: light;
    --bg: #f4f6fa;
    --bg-topbar: rgba(255, 255, 255, 0.90);
    --surface: #ffffff;
    --surface-2: #f1f5f9;
    --surface-hover: rgba(15, 23, 42, 0.035);
    --surface-inset: #f8fafc;
    --border: #e2e8f0;
    --border-strong: #cbd5e1;
    --text: #0f172a;
    --text-2: #334155;
    --muted: #64748b;
    --accent: #0284c7;
    --accent-soft: rgba(2, 132, 199, 0.10);
    --green: #16a34a;
    --green-soft: rgba(22, 163, 74, 0.10);
    --purple: #7c3aed;
    --purple-soft: rgba(124, 58, 237, 0.10);
    --amber: #d97706;
    --amber-soft: rgba(217, 119, 6, 0.10);
    --red: #dc2626;
    --red-soft: rgba(220, 38, 38, 0.10);
    --grid-line: rgba(15, 23, 42, 0.08);
    --ring: rgba(2, 132, 199, 0.35);
  }

  *, *::before, *::after { box-sizing: border-box; }

  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    min-height: 100%;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 13.5px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
    overflow-x: hidden;
  }

  .skip-link {
    position: absolute;
    left: -9999px;
    top: 8px;
    z-index: 100;
    padding: 8px 14px;
    border-radius: var(--radius-sm);
    background: var(--accent);
    color: #06121e;
    font-weight: 600;
    text-decoration: none;
  }
  .skip-link:focus { left: 16px; }

  :focus-visible {
    outline: 2px solid var(--ring);
    outline-offset: 2px;
  }

  .mono {
    font-family: var(--mono);
    font-variant-numeric: tabular-nums;
  }
  .num {
    text-align: right;
    font-variant-numeric: tabular-nums;
  }

  /* Full-width Sticky Top Command Bar */
  .topbar {
    position: sticky;
    top: 0;
    z-index: 40;
    width: 100%;
    min-height: 56px;
    padding: 8px 24px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    flex-wrap: wrap;
    background: var(--bg-topbar);
    backdrop-filter: blur(12px);
    -webkit-backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border);
  }

  .topbar-left {
    display: flex;
    align-items: center;
    gap: 14px;
    flex-wrap: wrap;
    min-width: 0;
  }

  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
  }

  .brand-mark {
    width: 30px;
    height: 30px;
    border-radius: 8px;
    display: grid;
    place-items: center;
    background: var(--accent-soft);
    border: 1px solid rgba(56, 189, 248, 0.28);
    color: var(--accent);
    flex-shrink: 0;
  }

  .brand-title {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .brand-title h1 {
    margin: 0;
    font-size: 14.5px;
    font-weight: 600;
    letter-spacing: -0.015em;
    color: var(--text);
    white-space: nowrap;
  }

  .version-tag {
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 500;
    padding: 2px 7px;
    border-radius: 999px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: var(--muted);
  }

  .v-sep {
    width: 1px;
    height: 18px;
    background: var(--border);
    flex-shrink: 0;
  }

  /* View Tabs */
  .nav-tabs {
    display: inline-flex;
    align-items: center;
    gap: 2px;
    padding: 3px;
    border-radius: 8px;
    background: var(--surface-inset);
    border: 1px solid var(--border);
  }

  .nav-tab {
    border: 0;
    background: transparent;
    color: var(--muted);
    font-family: inherit;
    font-size: 12px;
    font-weight: 500;
    padding: 5px 11px;
    border-radius: 6px;
    cursor: pointer;
    transition: background-color 0.14s ease, color 0.14s ease;
    white-space: nowrap;
  }
  .nav-tab:hover { color: var(--text); }
  .nav-tab.active {
    background: var(--surface-2);
    color: var(--text);
    box-shadow: inset 0 0 0 1px var(--border-strong);
  }

  .topbar-right {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }

  .health-strip {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .status-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    background: var(--surface);
    border: 1px solid var(--border);
    font-size: 11.5px;
    font-weight: 500;
    color: var(--text-2);
    white-space: nowrap;
  }

  .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--muted);
    flex-shrink: 0;
  }
  .dot.on {
    background: var(--green);
    box-shadow: 0 0 0 3px var(--green-soft);
  }
  .dot.off {
    background: var(--red);
    box-shadow: 0 0 0 3px var(--red-soft);
  }

  .status-text {
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--muted);
    white-space: nowrap;
  }
  .status-text.err { color: var(--red); }

  .btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    height: 30px;
    padding: 0 11px;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text-2);
    font-family: inherit;
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease;
    white-space: nowrap;
  }
  .btn:hover {
    background: var(--surface-2);
    border-color: var(--border-strong);
    color: var(--text);
  }
  .btn.active {
    background: var(--accent-soft);
    border-color: rgba(56, 189, 248, 0.36);
    color: var(--accent);
  }
  .btn-icon {
    width: 30px;
    padding: 0;
  }
  .btn svg {
    width: 13px;
    height: 13px;
    flex-shrink: 0;
  }

  @keyframes spin { to { transform: rotate(360deg); } }
  .spin { animation: spin 0.75s linear infinite; }

  /* Full-Width Workspace Container */
  .workspace {
    width: 100%;
    padding: 18px 24px 28px;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }

  .alert-banner {
    display: none;
    align-items: center;
    gap: 10px;
    padding: 10px 14px;
    border-radius: var(--radius);
    border: 1px solid rgba(245, 158, 11, 0.35);
    background: var(--amber-soft);
    color: var(--amber);
    font-size: 12.5px;
    font-weight: 500;
  }
  .alert-banner.visible { display: flex; }
  .alert-banner.danger {
    border-color: rgba(239, 68, 68, 0.35);
    background: var(--red-soft);
    color: var(--red);
  }

  /* 12-Column Responsive Grid */
  .grid-12 {
    display: grid;
    grid-template-columns: repeat(12, minmax(0, 1fr));
    gap: 14px;
    width: 100%;
  }

  .span-3 { grid-column: span 3; }
  .span-4 { grid-column: span 4; }
  .span-5 { grid-column: span 5; }
  .span-6 { grid-column: span 6; }
  .span-7 { grid-column: span 7; }
  .span-8 { grid-column: span 8; }
  .span-12 { grid-column: span 12; }

  /* KPI Telemetry Cards */
  .kpi-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 15px 18px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    transition: border-color 0.16s ease;
    position: relative;
    overflow: hidden;
  }
  .kpi-card:hover { border-color: var(--border-strong); }

  .kpi-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }

  .kpi-label {
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--muted);
  }

  .kpi-icon {
    width: 26px;
    height: 26px;
    border-radius: 6px;
    display: grid;
    place-items: center;
    flex-shrink: 0;
  }
  .kpi-icon.accent { background: var(--accent-soft); color: var(--accent); }
  .kpi-icon.green { background: var(--green-soft); color: var(--green); }
  .kpi-icon.purple { background: var(--purple-soft); color: var(--purple); }
  .kpi-icon.amber { background: var(--amber-soft); color: var(--amber); }

  .kpi-body {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }

  .kpi-val {
    font-family: var(--mono);
    font-size: 28px;
    font-weight: 600;
    line-height: 1.1;
    letter-spacing: -0.02em;
    font-variant-numeric: tabular-nums;
    color: var(--text);
  }
  .kpi-val.accent { color: var(--accent); }
  .kpi-val.green { color: var(--green); }
  .kpi-val.purple { color: var(--purple); }

  .kpi-badge {
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 500;
    padding: 2px 7px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--surface-2);
    color: var(--text-2);
  }
  .kpi-badge.accent { border-color: rgba(56, 189, 248, 0.26); background: var(--accent-soft); color: var(--accent); }
  .kpi-badge.green { border-color: rgba(34, 197, 94, 0.26); background: var(--green-soft); color: var(--green); }
  .kpi-badge.purple { border-color: rgba(167, 139, 250, 0.26); background: var(--purple-soft); color: var(--purple); }
  .kpi-badge.amber { border-color: rgba(245, 158, 11, 0.26); background: var(--amber-soft); color: var(--amber); }

  .kpi-sub {
    font-size: 12px;
    color: var(--muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* Panels */
  .panel {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    display: flex;
    flex-direction: column;
    min-width: 0;
    overflow: hidden;
  }

  .panel-head {
    min-height: 46px;
    padding: 10px 16px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    background: var(--surface);
  }

  .panel-title-wrap {
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
  }

  .panel-head h2 {
    margin: 0;
    font-size: 13px;
    font-weight: 600;
    color: var(--text);
    letter-spacing: -0.01em;
    white-space: nowrap;
  }

  .panel-meta {
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 500;
    padding: 2px 7px;
    border-radius: 999px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: var(--muted);
    white-space: nowrap;
  }

  .panel-body {
    padding: 14px 16px;
    display: flex;
    flex-direction: column;
    gap: 14px;
  }

  /* Breakdown Panel */
  .share-track {
    height: 9px;
    width: 100%;
    border-radius: 999px;
    background: var(--surface-inset);
    border: 1px solid var(--border);
    overflow: hidden;
    display: flex;
    gap: 2px;
    padding: 1px;
  }
  .share-cli {
    height: 100%;
    border-radius: 999px;
    background: var(--accent);
    transition: width 0.3s ease;
  }
  .share-mitm {
    height: 100%;
    border-radius: 999px;
    background: var(--purple);
    transition: width 0.3s ease;
  }

  .breakdown-stats {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 10px;
  }

  .stat-tile {
    padding: 10px 12px;
    border-radius: var(--radius-sm);
    background: var(--surface-inset);
    border: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    gap: 3px;
  }

  .stat-tile-lbl {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 11px;
    color: var(--muted);
    font-weight: 500;
  }

  .swatch {
    width: 8px;
    height: 8px;
    border-radius: 2px;
    flex-shrink: 0;
  }
  .swatch.cli { background: var(--accent); }
  .swatch.mitm { background: var(--purple); }
  .swatch.eff { background: var(--green); }
  .swatch.think { background: var(--amber); }

  .usage-stats {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 8px;
    margin-bottom: 10px;
  }

  .stat-tile-val {
    font-family: var(--mono);
    font-size: 13px;
    font-weight: 600;
    color: var(--text);
  }

  /* Sparkline Pulse Panel */
  .spark-meta-row {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }

  .spark-kv {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 11.5px;
    color: var(--muted);
  }
  .spark-kv strong {
    font-family: var(--mono);
    color: var(--text);
    font-weight: 600;
  }

  .spark-box {
    position: relative;
    width: 100%;
    background: var(--surface-inset);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 10px 12px 8px;
  }

  .spark-svg {
    width: 100%;
    height: 104px;
    display: block;
    overflow: visible;
  }

  .spark-bar {
    cursor: pointer;
    transition: opacity 0.12s ease;
  }
  .spark-bar:hover, .spark-bar:focus { opacity: 1 !important; }

  .spark-foot {
    margin-top: 8px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    font-size: 11px;
    color: var(--muted);
  }

  .spark-legend {
    display: inline-flex;
    align-items: center;
    gap: 12px;
  }
  .spark-legend span {
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }
  .spark-dot {
    width: 7px;
    height: 7px;
    border-radius: 2px;
  }

  .spark-hover {
    font-family: var(--mono);
    color: var(--text-2);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    max-width: 100%;
  }

  /* Toolbar & Inputs */
  .toolbar {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }

  .search-wrap {
    position: relative;
    display: inline-flex;
    align-items: center;
  }

  .search-input {
    height: 28px;
    width: 176px;
    padding: 0 10px;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border);
    background: var(--surface-inset);
    color: var(--text);
    font-family: var(--mono);
    font-size: 11.5px;
    transition: border-color 0.14s ease, width 0.14s ease;
  }
  .search-input::placeholder { color: var(--muted); }
  .search-input:focus {
    outline: none;
    border-color: var(--accent);
    width: 210px;
  }

  .chip-group {
    display: inline-flex;
    padding: 2px;
    border-radius: var(--radius-sm);
    background: var(--surface-inset);
    border: 1px solid var(--border);
    gap: 2px;
  }

  .chip {
    height: 22px;
    padding: 0 8px;
    border: 0;
    border-radius: 5px;
    background: transparent;
    color: var(--muted);
    font-family: inherit;
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
    transition: background-color 0.12s ease, color 0.12s ease;
  }
  .chip:hover { color: var(--text); }
  .chip.active {
    background: var(--accent-soft);
    color: var(--accent);
  }

  /* Tables */
  .table-wrap {
    width: 100%;
    max-height: 360px;
    overflow: auto;
  }

  .workspace.focused .table-wrap {
    max-height: calc(100vh - 230px);
  }

  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 12.5px;
  }

  thead th {
    position: sticky;
    top: 0;
    z-index: 2;
    background: var(--surface-2);
    color: var(--muted);
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    text-align: left;
    padding: 9px 14px;
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }
  thead th.num { text-align: right; }

  tbody td {
    padding: 8px 14px;
    border-bottom: 1px solid var(--border);
    color: var(--text-2);
    vertical-align: middle;
  }
  tbody tr:last-child td { border-bottom: 0; }
  tbody tr:hover td { background: var(--surface-hover); }

  .cmd-cell {
    max-width: 420px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    color: var(--text);
  }

  .bytes-flow {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    white-space: nowrap;
  }
  .bytes-arrow { color: var(--muted); }

  .top-save-wrap {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 4px;
  }
  .top-bar-track {
    width: 72px;
    height: 3px;
    border-radius: 999px;
    background: var(--surface-inset);
    overflow: hidden;
  }
  .top-bar-fill {
    height: 100%;
    border-radius: 999px;
    background: var(--green);
  }

  .pill {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2px 8px;
    border-radius: 999px;
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 500;
    border: 1px solid transparent;
    white-space: nowrap;
  }
  .pill.green { background: var(--green-soft); color: var(--green); border-color: rgba(34, 197, 94, 0.24); }
  .pill.blue { background: var(--accent-soft); color: var(--accent); border-color: rgba(56, 189, 248, 0.24); }
  .pill.amber { background: var(--amber-soft); color: var(--amber); border-color: rgba(245, 158, 11, 0.24); }
  .pill.red { background: var(--red-soft); color: var(--red); border-color: rgba(239, 68, 68, 0.24); }
  .pill.purple { background: var(--purple-soft); color: var(--purple); border-color: rgba(167, 139, 250, 0.24); }

  .empty-cell {
    text-align: center;
    padding: 28px 16px !important;
    color: var(--muted);
    font-size: 12.5px;
  }

  /* Debug Terminal Log Viewer */
  .logs {
    height: 360px;
    overflow: auto;
    background: var(--surface-inset);
    padding: 10px 14px;
    font-family: var(--mono);
    font-size: 11.5px;
    line-height: 1.55;
    color: var(--text-2);
    white-space: pre;
  }
  .logs.wrap { white-space: pre-wrap; word-break: break-word; }
  .workspace.focused .logs { height: calc(100vh - 230px); }

  .log-line {
    padding: 2px 6px;
    border-radius: 4px;
    border-left: 2px solid transparent;
  }
  .log-line:hover { background: var(--surface-hover); }
  .log-line.warn { border-left-color: var(--amber); color: var(--amber); }
  .log-line.err { border-left-color: var(--red); color: var(--red); background: var(--red-soft); }
  .log-line.hit { border-left-color: var(--accent); }

  /* Subtle Scrollbars */
  .table-wrap::-webkit-scrollbar,
  .logs::-webkit-scrollbar {
    width: 7px;
    height: 7px;
  }
  .table-wrap::-webkit-scrollbar-thumb,
  .logs::-webkit-scrollbar-thumb {
    background: var(--border-strong);
    border-radius: 999px;
  }
  .table-wrap::-webkit-scrollbar-track,
  .logs::-webkit-scrollbar-track {
    background: transparent;
  }

  /* Footer */
  .footer {
    width: 100%;
    padding: 12px 24px 18px;
    border-top: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    font-size: 11.5px;
    color: var(--muted);
  }
  .kbd {
    font-family: var(--mono);
    font-size: 10.5px;
    padding: 1px 5px;
    border-radius: 4px;
    background: var(--surface);
    border: 1px solid var(--border-strong);
    color: var(--text-2);
  }

  .is-hidden { display: none !important; }

  @media (max-width: 1200px) {
    .span-3 { grid-column: span 6; }
    .span-4, .span-5, .span-7, .span-8 { grid-column: span 12; }
  }

  @media (max-width: 720px) {
    .topbar { padding: 10px 14px; }
    .workspace { padding: 14px; }
    .footer { padding: 12px 14px; }
    .span-3, .span-6 { grid-column: span 12; }
    .breakdown-stats { grid-template-columns: 1fr; }
    .usage-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .v-sep { display: none; }
    .search-input, .search-input:focus { width: 140px; }
  }

  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation-duration: 0.01ms !important;
      animation-iteration-count: 1 !important;
      transition-duration: 0.01ms !important;
    }
  }
</style>
</head>
<body>
<a class="skip-link" href="#main">Skip to main content</a>

<header class="topbar">
  <div class="topbar-left">
    <div class="brand">
      <div class="brand-mark" aria-hidden="true">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="22 12 18 12 15 21 9 3 6 12 2 12"></polyline>
        </svg>
      </div>
      <div class="brand-title">
        <h1>AntigravityFrostByte Monitor</h1>
        <span id="app-version" class="version-tag">v-</span>
      </div>
    </div>

    <span class="v-sep" aria-hidden="true"></span>

    <nav class="nav-tabs" role="tablist" aria-label="Dashboard sections">
      <button type="button" class="nav-tab active" role="tab" aria-selected="true" data-tab="overview" onclick="setTab('overview', this)">Overview</button>
      <button type="button" class="nav-tab" role="tab" aria-selected="false" data-tab="cli" onclick="setTab('cli', this)">CLI Condenser</button>
      <button type="button" class="nav-tab" role="tab" aria-selected="false" data-tab="mitm" onclick="setTab('mitm', this)">MITM &amp; Logs</button>
    </nav>
  </div>

  <div class="topbar-right">
    <div class="health-strip" aria-label="Runtime health">
      <span class="status-pill"><span id="dot-plugin" class="dot" aria-hidden="true"></span><span id="lbl-plugin">Plugin</span></span>
      <span class="status-pill"><span id="dot-mitm" class="dot" aria-hidden="true"></span><span id="lbl-mitm">MITM :8082</span></span>
    </div>

    <span class="v-sep" aria-hidden="true"></span>

    <span id="last-updated" class="status-text" role="status" aria-live="polite" aria-atomic="true">Loading...</span>

    <button id="btn-auto" type="button" class="btn active" aria-pressed="true" onclick="toggleAuto()">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
        <polygon points="5 3 19 12 5 21 5 3"></polygon>
      </svg>
      <span id="btn-auto-lbl">Auto 3s: ON</span>
    </button>

    <button id="btn-refresh" type="button" class="btn" onclick="refreshNow()">
      <svg id="ico-refresh" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
        <polyline points="23 4 23 10 17 10"></polyline>
        <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path>
      </svg>
      <span>Refresh</span>
    </button>

    <button id="btn-theme" type="button" class="btn btn-icon" onclick="toggleTheme()" title="Toggle dark/light theme" aria-label="Toggle dark or light theme">
      <svg id="ico-theme" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
        <circle cx="12" cy="12" r="5"></circle>
        <line x1="12" y1="1" x2="12" y2="3"></line><line x1="12" y1="21" x2="12" y2="23"></line>
        <line x1="4.22" y1="4.22" x2="5.64" y2="5.64"></line><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"></line>
        <line x1="1" y1="12" x2="3" y2="12"></line><line x1="21" y1="12" x2="23" y2="12"></line>
        <line x1="4.22" y1="19.78" x2="5.64" y2="18.36"></line><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"></line>
      </svg>
    </button>
  </div>
</header>

<main id="main" class="workspace">
  <div id="alert-banner" class="alert-banner" role="alert">
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
      <path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path>
      <line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line>
    </svg>
    <span id="alert-text"></span>
  </div>

  <!-- KPI Strip -->
  <section id="sec-kpis" class="grid-12" aria-label="Key metrics">
    <article class="kpi-card span-3">
      <div class="kpi-head">
        <span class="kpi-label">Total Est. Tokens Saved</span>
        <span class="kpi-icon accent" aria-hidden="true">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"></path>
          </svg>
        </span>
      </div>
      <div class="kpi-body">
        <div id="kpi-total-tokens" class="kpi-val accent">0</div>
        <span id="kpi-total-badge" class="kpi-badge accent">combined</span>
      </div>
      <div id="kpi-total-sub" class="kpi-sub">CLI + MITM combined</div>
    </article>

    <article class="kpi-card span-3">
      <div class="kpi-head">
        <span class="kpi-label">CLI Hook Condenser</span>
        <span class="kpi-icon green" aria-hidden="true">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <polyline points="4 17 10 11 4 5"></polyline><line x1="12" y1="19" x2="20" y2="19"></line>
          </svg>
        </span>
      </div>
      <div class="kpi-body">
        <div id="kpi-cli-tokens" class="kpi-val green">0</div>
        <span id="kpi-cli-badge" class="kpi-badge green">0% saved</span>
      </div>
      <div id="kpi-cli-sub" class="kpi-sub">0 commands</div>
    </article>

    <article class="kpi-card span-3">
      <div class="kpi-head">
        <span class="kpi-label">MITM Context Summarizer</span>
        <span class="kpi-icon purple" aria-hidden="true">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <circle cx="12" cy="12" r="10"></circle><path d="M2 12h20"></path><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"></path>
          </svg>
        </span>
      </div>
      <div class="kpi-body">
        <div id="kpi-mitm-tokens" class="kpi-val purple">0</div>
        <span id="kpi-mitm-badge" class="kpi-badge purple">0% reduced</span>
      </div>
      <div id="kpi-mitm-sub" class="kpi-sub">0 requests</div>
    </article>

    <article class="kpi-card span-3">
      <div class="kpi-head">
        <span class="kpi-label">Cache &amp; Frozen Hits</span>
        <span class="kpi-icon amber" aria-hidden="true">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <ellipse cx="12" cy="5" rx="9" ry="3"></ellipse><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"></path><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"></path>
          </svg>
        </span>
      </div>
      <div class="kpi-body">
        <div id="kpi-hits" class="kpi-val">0</div>
        <span id="kpi-hits-badge" class="kpi-badge amber">prefix hits</span>
      </div>
      <div id="kpi-hits-sub" class="kpi-sub">CLI cache + MITM prefix hits</div>
    </article>
  </section>

  <!-- Insights Strip -->
  <section id="sec-insights" class="grid-12" aria-label="Savings distribution and trend">
    <article class="panel span-5">
      <div class="panel-head">
        <div class="panel-title-wrap">
          <h2>Savings Breakdown</h2>
        </div>
        <span id="breakdown-eff" class="panel-meta">0% overall reduction</span>
      </div>
      <div class="panel-body">
        <div class="share-track" role="img" aria-label="Token savings share between CLI and MITM">
          <div id="bar-cli" class="share-cli" style="width: 50%"></div>
          <div id="bar-mitm" class="share-mitm" style="width: 50%"></div>
        </div>
        <div class="breakdown-stats">
          <div class="stat-tile">
            <span class="stat-tile-lbl"><span class="swatch cli"></span>CLI Condenser</span>
            <span id="leg-cli" class="stat-tile-val">0% (0)</span>
          </div>
          <div class="stat-tile">
            <span class="stat-tile-lbl"><span class="swatch mitm"></span>MITM Proxy</span>
            <span id="leg-mitm" class="stat-tile-val">0% (0)</span>
          </div>
          <div class="stat-tile">
            <span class="stat-tile-lbl"><span class="swatch eff"></span>MITM Reduction</span>
            <span id="leg-mitm-eff" class="stat-tile-val">0.0%</span>
          </div>
        </div>
      </div>
    </article>

    <article class="panel span-7">
      <div class="panel-head">
        <div class="panel-title-wrap">
          <h2>Recent CLI Savings Pulse</h2>
          <span id="spark-range" class="panel-meta">0 runs</span>
        </div>
        <div class="spark-meta-row">
          <span class="spark-kv">Avg <strong id="spark-avg">~0</strong> tok/cmd</span>
          <span class="spark-kv">Peak <strong id="spark-peak">~0</strong></span>
        </div>
      </div>
      <div class="panel-body">
        <div class="spark-box">
          <svg id="cli-spark" class="spark-svg" viewBox="0 0 680 104" preserveAspectRatio="none" role="img" aria-label="Recent CLI token savings trend"></svg>
          <div class="spark-foot">
            <div class="spark-legend">
              <span><span class="spark-dot" style="background:var(--green)"></span>Condensed</span>
              <span><span class="spark-dot" style="background:var(--accent)"></span>Cache hit</span>
              <span><span class="spark-dot" style="background:var(--red)"></span>Non-zero exit</span>
            </div>
            <span id="spark-hover" class="spark-hover">Hover or focus a bar to inspect command</span>
          </div>
        </div>
      </div>
    </article>
  </section>

  <!-- Data Tables & Logs -->
  <section class="grid-12" aria-label="Activity tables and live logs">
    <article id="panel-cli-recent" class="panel span-7">
      <div class="panel-head">
        <div class="panel-title-wrap">
          <h2>Recent CLI Commands</h2>
          <span id="cli-count" class="panel-meta">0</span>
        </div>
        <div class="toolbar">
          <div class="search-wrap">
            <input id="cli-filter" class="search-input" type="search" placeholder="Filter command... (/)" aria-label="Filter recent CLI commands" oninput="applyFilters()" />
          </div>
          <div class="chip-group" role="group" aria-label="Filter CLI mode">
            <button type="button" class="chip active" data-mode="all" aria-pressed="true" onclick="setCliMode('all', this)">All</button>
            <button type="button" class="chip" data-mode="cached" aria-pressed="false" onclick="setCliMode('cached', this)">Cache</button>
            <button type="button" class="chip" data-mode="err" aria-pressed="false" onclick="setCliMode('err', this)">Errors</button>
          </div>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Time</th><th>Command</th><th class="num">Bytes</th><th class="num">Saved</th><th>Mode</th></tr></thead>
          <tbody id="tbl-cli"></tbody>
        </table>
      </div>
    </article>

    <article id="panel-mitm-recent" class="panel span-5">
      <div class="panel-head">
        <div class="panel-title-wrap">
          <h2>Recent MITM Intercepts</h2>
          <span id="mitm-count" class="panel-meta">0</span>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Time</th><th class="num">Msgs / Bnd</th><th class="num">Chars</th><th>Status</th></tr></thead>
          <tbody id="tbl-mitm"></tbody>
        </table>
      </div>
    </article>

    <article id="panel-cli-top" class="panel span-5">
      <div class="panel-head">
        <div class="panel-title-wrap">
          <h2>Top Token-Saving Commands</h2>
          <span id="top-count" class="panel-meta">top 10</span>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Command</th><th class="num">Runs</th><th class="num">Bytes</th><th class="num">Est. Saved</th></tr></thead>
          <tbody id="tbl-top"></tbody>
        </table>
      </div>
    </article>

    <article id="panel-mitm-logs" class="panel span-7">
      <div class="panel-head">
        <div class="panel-title-wrap">
          <h2>MITM Live Debug Log</h2>
          <span id="log-count" class="panel-meta">latest 30 lines</span>
        </div>
        <div class="toolbar">
          <input id="log-filter" class="search-input" type="search" placeholder="Filter logs..." aria-label="Filter MITM debug logs" oninput="applyFilters()" />
          <div class="chip-group" role="group" aria-label="Filter log level">
            <button type="button" class="chip active" data-log="all" aria-pressed="true" onclick="setLogMode('all', this)">All</button>
            <button type="button" class="chip" data-log="warn" aria-pressed="false" onclick="setLogMode('warn', this)">Warn/Err</button>
          </div>
          <button id="btn-wrap" type="button" class="btn" aria-pressed="false" onclick="toggleLogWrap()" title="Toggle line wrap">Wrap</button>
          <button id="btn-copy-logs" type="button" class="btn" onclick="copyLogs()" title="Copy visible debug logs">Copy</button>
        </div>
      </div>
      <div id="mitm-debug" class="logs mono" tabindex="0" aria-label="MITM debug log output">No debug logs yet.</div>
    </article>

    <article id="panel-output-usage" class="panel span-12">
      <div class="panel-head">
        <div class="panel-title-wrap">
          <h2>Output &amp; Thinking Tokens</h2>
          <span id="usage-count" class="panel-meta">0 turns</span>
        </div>
        <div class="toolbar">
          <div class="chip-group" role="group" aria-label="Filter usage model scope">
            <button type="button" class="chip active" data-usage="main" aria-pressed="true" onclick="setUsageScope('main', this)">Main Model</button>
            <button type="button" class="chip" data-usage="all" aria-pressed="false" onclick="setUsageScope('all', this)">All (+Helper)</button>
            <button type="button" class="chip" data-usage="anomalies" aria-pressed="false" onclick="setUsageScope('anomalies', this)">Anomalies</button>
          </div>
          <span id="shaping-badge" class="pill">Shaping: OFF</span>
        </div>
      </div>
      <div class="panel-body" style="padding-bottom:8px;">
        <div class="usage-stats">
          <div class="stat-tile">
            <span class="stat-tile-lbl"><span class="swatch mitm"></span>Output Tokens</span>
            <span id="u-output-tok" class="stat-tile-val">0</span>
          </div>
          <div class="stat-tile">
            <span class="stat-tile-lbl"><span class="swatch think"></span>Thinking Tokens</span>
            <span id="u-think-tok" class="stat-tile-val">0 (0%)</span>
          </div>
          <div class="stat-tile">
            <span class="stat-tile-lbl"><span class="swatch cli"></span>Avg Output / Turn</span>
            <span id="u-avg-out" class="stat-tile-val">0</span>
          </div>
          <div class="stat-tile">
            <span class="stat-tile-lbl"><span class="swatch eff"></span>Prompt Cache Read</span>
            <span id="u-cache-pct" class="stat-tile-val">0%</span>
          </div>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Time</th><th>Turn</th><th>Model</th><th class="num">Prompt / Cached</th><th class="num">Output (Text + Think)</th><th class="num">Latency</th></tr></thead>
          <tbody id="tbl-usage"></tbody>
        </table>
      </div>
    </article>
  </section>
</main>

<footer class="footer">
  <span>AntigravityFrostByte Local Telemetry · Auto-pauses when tab is hidden</span>
  <span>Shortcuts: <span class="kbd">/</span> filter commands · <span class="kbd">r</span> refresh now</span>
</footer>

<script>
let autoRefresh = true;
let cliModeFilter = 'all';
let logModeFilter = 'all';
let usageScopeFilter = 'main';
let activeTab = 'overview';
let latestData = null;
let plainLogLines = [];

(function initTheme() {
  try {
    if (localStorage.getItem('frostbyte_theme') === 'light') {
      document.documentElement.setAttribute('data-theme', 'light');
    }
  } catch (e) {}
})();

function toggleTheme() {
  const isLight = document.documentElement.getAttribute('data-theme') === 'light';
  if (isLight) {
    document.documentElement.removeAttribute('data-theme');
    try { localStorage.setItem('frostbyte_theme', 'dark'); } catch (e) {}
  } else {
    document.documentElement.setAttribute('data-theme', 'light');
    try { localStorage.setItem('frostbyte_theme', 'light'); } catch (e) {}
  }
}

function fmtNum(n) { return Number(n || 0).toLocaleString(); }
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function shortTime(ts) {
  if (!ts) return '-';
  const t = ts.indexOf('T');
  return t !== -1 ? ts.slice(t + 1, t + 9) : ts.slice(0, 19);
}

function setTab(tab, el) {
  activeTab = tab;
  document.querySelectorAll('.nav-tab').forEach(b => {
    const on = b === el;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', String(on));
  });

  const ws = document.getElementById('main');
  const kpis = document.getElementById('sec-kpis');
  const insights = document.getElementById('sec-insights');
  const pCliRec = document.getElementById('panel-cli-recent');
  const pCliTop = document.getElementById('panel-cli-top');
  const pMitmRec = document.getElementById('panel-mitm-recent');
  const pMitmLog = document.getElementById('panel-mitm-logs');
  const pOutUsage = document.getElementById('panel-output-usage');

  [pCliRec, pCliTop, pMitmRec, pMitmLog, pOutUsage].forEach(p => {
    p.classList.remove('is-hidden', 'span-4', 'span-5', 'span-7', 'span-8');
  });

  if (tab === 'overview') {
    ws.classList.remove('focused');
    kpis.classList.remove('is-hidden');
    insights.classList.remove('is-hidden');
    pCliRec.classList.add('span-7');
    pMitmRec.classList.add('span-5');
    pCliTop.classList.add('span-5');
    pMitmLog.classList.add('span-7');
  } else if (tab === 'cli') {
    ws.classList.add('focused');
    kpis.classList.add('is-hidden');
    insights.classList.add('is-hidden');
    pMitmRec.classList.add('is-hidden');
    pMitmLog.classList.add('is-hidden');
    pOutUsage.classList.add('is-hidden');
    pCliRec.classList.add('span-8');
    pCliTop.classList.add('span-4');
  } else {
    ws.classList.add('focused');
    kpis.classList.add('is-hidden');
    insights.classList.add('is-hidden');
    pCliRec.classList.add('is-hidden');
    pCliTop.classList.add('is-hidden');
    pMitmRec.classList.add('span-5');
    pMitmLog.classList.add('span-7');
  }
}

async function refreshNow() {
  const ico = document.getElementById('ico-refresh');
  const statusEl = document.getElementById('last-updated');
  ico.classList.add('spin');
  try {
    const res = await fetch('/api/metrics', { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    latestData = data;
    render(data);
    statusEl.className = 'status-text';
    statusEl.textContent = 'Updated ' + new Date().toLocaleTimeString();
  } catch (e) {
    statusEl.className = 'status-text err';
    statusEl.textContent = 'Disconnected';
    showBanner('Lost connection to /api/metrics. Retrying every 3 seconds...', true);
  } finally {
    ico.classList.remove('spin');
  }
}

function toggleAuto() {
  autoRefresh = !autoRefresh;
  const btn = document.getElementById('btn-auto');
  document.getElementById('btn-auto-lbl').textContent = autoRefresh ? 'Auto 3s: ON' : 'Auto 3s: OFF';
  btn.classList.toggle('active', autoRefresh);
  btn.setAttribute('aria-pressed', String(autoRefresh));
}

function setCliMode(mode, el) {
  cliModeFilter = mode;
  document.querySelectorAll('.chip[data-mode]').forEach(c => {
    const active = c === el;
    c.classList.toggle('active', active);
    c.setAttribute('aria-pressed', String(active));
  });
  applyFilters();
}

function setLogMode(mode, el) {
  logModeFilter = mode;
  document.querySelectorAll('.chip[data-log]').forEach(c => {
    const active = c === el;
    c.classList.toggle('active', active);
    c.setAttribute('aria-pressed', String(active));
  });
  applyFilters();
}

function setUsageScope(scope, el) {
  usageScopeFilter = scope;
  document.querySelectorAll('.chip[data-usage]').forEach(c => {
    const active = c === el;
    c.classList.toggle('active', active);
    c.setAttribute('aria-pressed', String(active));
  });
  if (latestData) renderOutputUsage(latestData);
}

function toggleLogWrap() {
  const box = document.getElementById('mitm-debug');
  const btn = document.getElementById('btn-wrap');
  const on = box.classList.toggle('wrap');
  btn.classList.toggle('active', on);
  btn.setAttribute('aria-pressed', String(on));
}

function applyFilters() {
  if (latestData) renderFilteredTables(latestData);
}

function copyLogs() {
  const text = plainLogLines.join('\n') || document.getElementById('mitm-debug').textContent || '';
  const btn = document.getElementById('btn-copy-logs');
  if (navigator.clipboard && text) {
    navigator.clipboard.writeText(text).then(() => {
      btn.textContent = 'Copied';
      setTimeout(() => { btn.textContent = 'Copy'; }, 1500);
    }).catch(() => {});
  }
}

function showBanner(msg, danger) {
  const b = document.getElementById('alert-banner');
  document.getElementById('alert-text').textContent = msg;
  b.classList.toggle('danger', Boolean(danger));
  b.classList.toggle('visible', Boolean(msg));
}

function inspectPulse(cmd, tokens, pct, cached) {
  const el = document.getElementById('spark-hover');
  const tag = cached ? ' [CACHE HIT]' : '';
  if (el) el.textContent = `${cmd}${tag} — ~${fmtNum(tokens)} tokens (${pct}% saved)`;
}

function renderSparkline(cliRows) {
  const svg = document.getElementById('cli-spark');
  const avgEl = document.getElementById('spark-avg');
  const peakEl = document.getElementById('spark-peak');
  const rangeEl = document.getElementById('spark-range');
  const pts = (cliRows || []).slice(0, 24).reverse();

  if (!pts.length) {
    svg.innerHTML = '<line x1="0" y1="88" x2="680" y2="88" stroke="var(--grid-line)" stroke-width="1"/><text x="340" y="54" text-anchor="middle" fill="var(--muted)" font-size="12">No CLI runs recorded yet</text>';
    avgEl.textContent = '~0';
    peakEl.textContent = '~0';
    rangeEl.textContent = '0 runs';
    return;
  }

  const vals = pts.map(r => Number(r.est_tokens_saved || 0));
  const cacheCount = pts.filter(r => Boolean(r.cached)).length;
  const maxVal = Math.max(1, ...vals);
  const avg = Math.round(vals.reduce((a, b) => a + b, 0) / vals.length);
  avgEl.textContent = '~' + fmtNum(avg);
  peakEl.textContent = '~' + fmtNum(Math.max(...vals));
  rangeEl.textContent = cacheCount > 0
    ? `last ${pts.length} runs · ${cacheCount} cache`
    : `last ${pts.length} runs`;

  const w = 680, h = 104, padX = 6, topPad = 10, botPad = 8;
  const plotH = h - topPad - botPad;
  const grid = [0.25, 0.5, 0.75, 1].map(f => {
    const gy = (topPad + plotH * (1 - f)).toFixed(1);
    return `<line x1="0" y1="${gy}" x2="${w}" y2="${gy}" stroke="var(--grid-line)" stroke-dasharray="3 4" stroke-width="1"/>`;
  }).join('');

  const slot = (w - padX * 2) / pts.length;
  const barW = Math.max(8, Math.min(24, slot - 4));

  const bars = vals.map((v, i) => {
    const isCached = Boolean(pts[i].cached);
    const bh = Math.max(isCached ? 8 : 4, Math.round((plotH * v) / maxVal));
    const x = padX + i * slot + (slot - barW) / 2;
    const y = h - botPad - bh;
    const fill = isCached ? 'var(--accent)' : (pts[i].exit_code !== 0 ? 'var(--red)' : 'var(--green)');
    const raw = Number(pts[i].raw_bytes || 0);
    const out = Number(pts[i].out_bytes || 0);
    const pct = raw > 0 ? Math.max(0, Math.round(((raw - out) / raw) * 100)) : 0;
    const cmdAttr = esc(pts[i].cmd || '(cmd)');
    const modeTag = isCached ? ' [CACHE HIT]' : '';
    const marker = isCached
      ? `<circle cx="${(x + barW / 2).toFixed(1)}" cy="${Math.max(4, y - 4)}" r="2.5" fill="var(--accent)" />`
      : '';
    return `<rect class="spark-bar" tabindex="0" x="${x.toFixed(1)}" y="${y}" width="${barW.toFixed(1)}" height="${bh}" rx="3" fill="${fill}" opacity="${isCached ? '0.96' : '0.86'}" onmouseenter="inspectPulse('${cmdAttr.replace(/'/g, '&#39;')}', ${v}, ${pct}, ${isCached})" onfocus="inspectPulse('${cmdAttr.replace(/'/g, '&#39;')}', ${v}, ${pct}, ${isCached})"><title>${cmdAttr}${modeTag}: ~${fmtNum(v)} tokens (${pct}%)</title></rect>${marker}`;
  }).join('');

  svg.innerHTML = grid + `<line x1="0" y1="${h - botPad}" x2="${w}" y2="${h - botPad}" stroke="var(--border)" stroke-width="1"/>` + bars;
}

function renderOutputUsage(d) {
  const mitm = (d && d.mitm) || {};
  const outU = mitm.output_usage || {};
  const mainU = outU.main || outU;
  const sc = outU.shaping_config || {};
  const shapeParts = [];
  if (sc.adaptive_thinking) shapeParts.push(`adaptive:${sc.routine_thinking_level || 'LOW'}`);
  if (sc.thinking_budget_cap > 0) shapeParts.push(`thinkCap:${sc.thinking_budget_cap}`);
  if (sc.max_output_tokens_cap > 0) shapeParts.push(`maxOut:${sc.max_output_tokens_cap}`);
  const sb = document.getElementById('shaping-badge');
  if (shapeParts.length) {
    sb.className = 'pill green';
    sb.textContent = `Shaping: ${shapeParts.join(' · ')} (${fmtNum(outU.budget_shaped_turns || 0)}x)`;
  } else {
    sb.className = 'pill';
    sb.textContent = `Shaping: OFF (${fmtNum(outU.budget_shaped_turns || 0)} shaped)`;
  }

  const useAll = usageScopeFilter === 'all';
  const stat = useAll ? outU : mainU;
  const mainTurns = Number(mainU.turns || 0);
  const helperTurns = Number(outU.helper_turns || 0);
  const anomaliesCount = Number(outU.cache_drops || 0) + Number(outU.high_thought_turns || 0);
  document.getElementById('usage-count').textContent =
    `${fmtNum(mainTurns)} main · ${fmtNum(helperTurns)} helper` +
    (anomaliesCount > 0 ? ` · ${fmtNum(anomaliesCount)} alerts` : '');

  document.getElementById('u-output-tok').textContent =
    `${fmtNum(stat.output_tokens || 0)} (${fmtNum(stat.candidates_tokens || 0)} text)`;
  document.getElementById('u-think-tok').textContent =
    `${fmtNum(stat.thoughts_tokens || 0)} (${stat.thoughts_share_pct || 0}%)`;
  document.getElementById('u-avg-out').textContent = fmtNum(stat.avg_output_per_turn || 0);
  document.getElementById('u-cache-pct').textContent = `${stat.cache_hit_pct || 0}%`;

  const allRows = outU.recent || [];
  const usageRows = allRows.filter(r => {
    if (usageScopeFilter === 'main') return !r.is_helper;
    if (usageScopeFilter === 'anomalies') return Boolean(r.cache_drop || r.high_thoughts || r.turn_kind === 'tool_error');
    return true;
  });

  document.getElementById('tbl-usage').innerHTML = usageRows.map(r => {
    const tk = String(r.turn_kind || 'reasoning');
    let turnPill = r.is_helper
      ? '<span class="pill">helper</span>'
      : `<span class="pill blue">${esc(tk)}</span>`;
    if (!r.is_helper && tk === 'routine_tool') turnPill = '<span class="pill green">routine_tool</span>';
    else if (!r.is_helper && tk === 'tool_error') turnPill = '<span class="pill red">tool_error</span>';
    if (r.budget_shaped) turnPill += ' <span class="pill amber">shaped</span>';
    if (r.cache_drop) turnPill += ' <span class="pill red">cache drop</span>';
    if (r.high_thoughts) turnPill += ' <span class="pill amber">high think</span>';
    const mdl = String(r.model || '-').replace(/^models\//, '');
    const promptCell = `<span class="bytes-flow">${fmtNum(r.prompt_tokens)}<span class="bytes-arrow">/</span>${fmtNum(r.cached_tokens)}</span>`;
    const outCell = `${fmtNum(r.output_tokens)} <span class="muted">(${fmtNum(r.candidates_tokens)}+${fmtNum(r.thoughts_tokens)})</span>`;
    return `<tr>
      <td class="mono">${esc(shortTime(r.ts))}</td>
      <td>${turnPill}</td>
      <td class="mono cmd-cell" title="${esc(mdl)}">${esc(mdl)}</td>
      <td class="mono num">${promptCell}</td>
      <td class="mono num">${outCell}</td>
      <td class="mono num">${fmtNum(r.elapsed_ms)}ms</td>
    </tr>`;
  }).join('') || '<tr><td colspan="6" class="empty-cell">No matching LLM turns recorded yet.</td></tr>';
}

function render(d) {
  document.getElementById('app-version').textContent = 'v' + (d.version || '-');
  const rt = d.runtime || {};
  document.getElementById('dot-plugin').className = 'dot ' + (rt.plugin_healthy ? 'on' : 'off');
  document.getElementById('lbl-plugin').textContent = rt.plugin_healthy ? 'Plugin OK' : 'Plugin Issue';
  document.getElementById('dot-mitm').className = 'dot ' + (rt.mitm_active ? 'on' : 'off');
  document.getElementById('lbl-mitm').textContent = `MITM :${rt.mitm_port || 8082} ` + (rt.mitm_active ? 'ON' : 'OFF');

  if (!rt.plugin_healthy && Array.isArray(rt.plugin_issues) && rt.plugin_issues.length) {
    showBanner('Plugin issue: ' + rt.plugin_issues.join('; '), false);
  } else {
    showBanner('', false);
  }

  const totals = d.totals || {};
  const cliSum = (d.cli && d.cli.summary) || {};
  const mitm = d.mitm || {};

  const cliTok = Number(totals.cli_tokens_saved || 0);
  const mitmTok = Number(totals.mitm_tokens_saved || 0);
  const allTok = Math.max(0, cliTok + mitmTok);

  document.getElementById('kpi-total-tokens').textContent = fmtNum(totals.est_tokens_saved);
  document.getElementById('kpi-total-badge').textContent = `${fmtNum(allTok)} tok`;
  document.getElementById('kpi-total-sub').textContent =
    `CLI: ${fmtNum(cliTok)} tok · MITM: ${fmtNum(mitmTok)} tok`;

  document.getElementById('kpi-cli-tokens').textContent = fmtNum(cliSum.total_est_tokens_saved);
  document.getElementById('kpi-cli-badge').textContent = `${cliSum.savings_percent || 0}% saved`;
  document.getElementById('kpi-cli-sub').textContent =
    `${fmtNum(cliSum.total_commands)} commands condensed`;

  const mitmRaw = Number(mitm.raw_chars || 0);
  const mitmSaved = Number(mitm.chars_saved || 0);
  const mitmEff = mitmRaw > 0 ? ((mitmSaved / mitmRaw) * 100).toFixed(1) : '0.0';

  document.getElementById('kpi-mitm-tokens').textContent = fmtNum(mitm.est_tokens_saved);
  document.getElementById('kpi-mitm-badge').textContent = `${mitmEff}% reduced`;
  document.getElementById('kpi-mitm-sub').textContent =
    `${fmtNum(mitm.requests)} reqs · ${fmtNum(mitm.rewrites)} rewrites · ${fmtNum(mitm.frozen_prefixes)} frozen`;

  const totalHits = Number(cliSum.cache_hits || 0) + Number(mitm.frozen_hits || 0);
  document.getElementById('kpi-hits').textContent = fmtNum(totalHits);
  document.getElementById('kpi-hits-badge').textContent = `${fmtNum(mitm.frozen_prefixes)} prefixes`;
  document.getElementById('kpi-hits-sub').textContent =
    `CLI cache: ${fmtNum(cliSum.cache_hits)} · MITM frozen: ${fmtNum(mitm.frozen_hits)}`;

  // Breakdown bar
  const cliPct = allTok > 0 ? Math.round((cliTok / allTok) * 100) : 50;
  const mitmPct = allTok > 0 ? (100 - cliPct) : 50;
  document.getElementById('bar-cli').style.width = cliPct + '%';
  document.getElementById('bar-mitm').style.width = mitmPct + '%';
  document.getElementById('leg-cli').textContent = `${allTok > 0 ? cliPct : 0}% (${fmtNum(cliTok)})`;
  document.getElementById('leg-mitm').textContent = `${allTok > 0 ? mitmPct : 0}% (${fmtNum(mitmTok)})`;
  document.getElementById('leg-mitm-eff').textContent = `${mitmEff}%`;
  document.getElementById('breakdown-eff').textContent =
    `CLI ${cliSum.savings_percent || 0}% · MITM ${mitmEff}%`;

  renderSparkline((d.cli && d.cli.recent) || []);

  renderOutputUsage(d);

  // MITM recent
  const mitmRows = mitm.recent || [];
  document.getElementById('mitm-count').textContent = `${mitmRows.length} recent`;
  document.getElementById('tbl-mitm').innerHTML = mitmRows.map(r => {
    let badge = '<span class="pill blue">frozen hit</span>';
    if (r.fresh) badge = '<span class="pill green">fresh</span>';
    else if (r.extended) badge = '<span class="pill amber">extended</span>';
    const chars = (r.raw_chars || r.out_chars)
      ? `<span class="bytes-flow">${fmtNum(r.raw_chars)}<span class="bytes-arrow">→</span>${fmtNum(r.out_chars)}</span>`
      : (r.prefix_saved_chars ? `<span class="muted">reused −${fmtNum(r.prefix_saved_chars)}c</span>` : '<span class="muted">cached prefix</span>');
    return `<tr>
      <td class="mono">${esc(shortTime(r.ts))}</td>
      <td class="mono num">${fmtNum(r.messages)} / ${fmtNum(r.boundary)}</td>
      <td class="mono num">${chars}</td>
      <td>${badge}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="4" class="empty-cell">No MITM intercepts recorded yet.</td></tr>';

  // Top commands
  const topRows = cliSum.top_commands || [];
  const maxTopTok = Math.max(1, ...topRows.map(r => Number(r.est_tokens_saved || 0)));
  document.getElementById('top-count').textContent = `top ${topRows.length}`;
  document.getElementById('tbl-top').innerHTML = topRows.map(r => {
    const tok = Number(r.est_tokens_saved || 0);
    const barW = Math.max(4, Math.round((tok / maxTopTok) * 100));
    return `<tr>
      <td class="mono cmd-cell" title="${esc(r.cmd)}">${esc(r.cmd)}</td>
      <td class="mono num">${fmtNum(r.count)}x</td>
      <td class="mono num"><span class="bytes-flow">${fmtNum(r.raw_bytes)}<span class="bytes-arrow">→</span>${fmtNum(r.out_bytes)}</span></td>
      <td class="mono num">
        <div class="top-save-wrap">
          <span>~${fmtNum(tok)}</span>
          <div class="top-bar-track"><div class="top-bar-fill" style="width:${barW}%"></div></div>
        </div>
      </td>
    </tr>`;
  }).join('') || '<tr><td colspan="4" class="empty-cell">No command savings recorded yet.</td></tr>';

  renderFilteredTables(d);
}

function renderFilteredTables(d) {
  const q = (document.getElementById('cli-filter').value || '').trim().toLowerCase();
  const allCli = (d.cli && d.cli.recent) || [];
  const filteredCli = allCli.filter(r => {
    if (cliModeFilter === 'cached' && !r.cached) return false;
    if (cliModeFilter === 'err' && r.exit_code === 0) return false;
    if (q && !String(r.cmd || '').toLowerCase().includes(q) && !String(r.strategy || '').toLowerCase().includes(q)) return false;
    return true;
  });

  document.getElementById('cli-count').textContent =
    filteredCli.length === allCli.length ? `${allCli.length} recent` : `${filteredCli.length} / ${allCli.length}`;

  document.getElementById('tbl-cli').innerHTML = filteredCli.map(r => {
    const strat = r.cached ? '<span class="pill blue">cache</span>' :
      (r.exit_code !== 0 ? `<span class="pill red">${esc(r.strategy)} (${r.exit_code})</span>` :
      `<span class="pill green">${esc(r.strategy)}</span>`);
    return `<tr>
      <td class="mono">${esc(shortTime(r.ts))}</td>
      <td class="mono cmd-cell" title="${esc(r.cmd)}">${esc(r.cmd)}</td>
      <td class="mono num"><span class="bytes-flow">${fmtNum(r.raw_bytes)}<span class="bytes-arrow">→</span>${fmtNum(r.out_bytes)}</span></td>
      <td class="mono num">~${fmtNum(r.est_tokens_saved)}</td>
      <td>${strat}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="5" class="empty-cell">No matching CLI commands.</td></tr>';

  const logQ = (document.getElementById('log-filter').value || '').trim().toLowerCase();
  const rawLines = (d.mitm && d.mitm.debug_tail) || [];
  const lines = rawLines.filter(l => {
    const low = l.toLowerCase();
    if (logModeFilter === 'warn' && !low.includes('err') && !low.includes('warn') && !low.includes('fail')) return false;
    if (logQ && !low.includes(logQ)) return false;
    return true;
  });

  plainLogLines = lines;
  document.getElementById('log-count').textContent = `${lines.length} lines`;
  const logBox = document.getElementById('mitm-debug');
  if (!lines.length) {
    logBox.textContent = 'No matching debug logs.';
    return;
  }
  logBox.innerHTML = lines.map(l => {
    const low = l.toLowerCase();
    let cls = 'log-line';
    if (low.includes('error') || low.includes('fail') || low.includes('exception')) cls += ' err';
    else if (low.includes('warn')) cls += ' warn';
    else if (low.includes('frozen') || low.includes('rewrite')) cls += ' hit';
    return `<div class="${cls}">${esc(l)}</div>`;
  }).join('');
}

document.addEventListener('keydown', e => {
  const tag = (e.target && e.target.tagName) || '';
  if (tag === 'INPUT' || tag === 'TEXTAREA') {
    if (e.key === 'Escape') e.target.blur();
    return;
  }
  if (e.key === '/') {
    e.preventDefault();
    const el = document.getElementById('cli-filter');
    if (el) el.focus();
  } else if (e.key === 'r' || e.key === 'R') {
    refreshNow();
  }
});

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && autoRefresh) refreshNow();
});

refreshNow();
setInterval(() => {
  if (autoRefresh && !document.hidden) refreshNow();
}, 3000);
</script>
</body>
</html>
"""


def render_dashboard_html() -> str:
    """Return the self-contained dashboard HTML page."""
    return _DASHBOARD_HTML


def make_handler(config: Config, *, mitm_dir: Path | None = None, mitm_port: int = 8082):
    """Create a request handler bound to the given Config."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in {"/", "/index.html"}:
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", render_dashboard_html().encode("utf-8"))
                return
            if path == "/api/metrics":
                payload = collect_metrics(config, mitm_dir=mitm_dir, mitm_port=mitm_port)
                self._send(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                )
                return
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")

    return _Handler


def serve_dashboard(
    config: Config,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    mitm_port: int = 8082,
    open_browser: bool = True,
) -> int:
    """Start the blocking HTTP dashboard server until interrupted."""
    server = ThreadingHTTPServer((host, port), make_handler(config, mitm_port=mitm_port))
    url = f"http://{host}:{server.server_port}/"
    print(f"AntigravityFrostByte Monitor running at {url} (Press Ctrl+C to stop)", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
