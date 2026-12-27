"""JSONL token-savings ledger and stats aggregator for AntigravityFrostByte."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_DISK_SCAN_PREFIXES = ("repo_map_", "refs_", "mcp_doc_drift")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _parse_ts_seconds(ts: str) -> float | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def estimate_cached_cost_usd(
    tokens_saved: int,
    *,
    price_per_1m_in: float = 3.0,
    reread_turns: int = 8,
    cache_write_mult: float = 1.25,
    cache_read_mult: float = 0.10,
) -> dict[str, Any]:
    """Estimate USD saved under a prompt-cached billing model vs uncached input."""
    toks = max(0, int(tokens_saved))
    turns = max(1, int(reread_turns))
    unit = max(0.0, float(price_per_1m_in)) / 1_000_000.0
    cached_usd = toks * unit * (cache_write_mult + max(0, turns - 1) * cache_read_mult)
    uncached_usd = toks * unit * turns
    return {
        "cached_usd": round(cached_usd, 4),
        "uncached_usd": round(uncached_usd, 4),
        "price_per_1m_in": price_per_1m_in,
        "reread_turns": turns,
        "cache_write_mult": cache_write_mult,
        "cache_read_mult": cache_read_mult,
    }


class SavingsLedger:
    """Append-only JSONL ledger tracking raw vs condensed bytes per command."""

    def __init__(self, ledger_path: Path) -> None:
        self.ledger_path = ledger_path

    def record(
        self,
        *,
        cmd: str,
        cwd: str,
        raw_bytes: int,
        out_bytes: int,
        est_tokens_saved: int,
        exit_code: int,
        cached: bool = False,
        strategy: str = "clean",
        session_id: str | None = None,
        ts: str | None = None,
    ) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": ts or _utc_now_iso(),
            "session_id": session_id or os.environ.get("FROSTBYTE_SESSION_ID", ""),
            "cmd": cmd,
            "cwd": cwd,
            "raw_bytes": raw_bytes,
            "out_bytes": out_bytes,
            "est_tokens_saved": est_tokens_saved,
            "exit_code": exit_code,
            "cached": cached,
            "strategy": strategy,
        }
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def read_events(self) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        events: list[dict[str, Any]] = []
        with self.ledger_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    events.append(obj)
        return events

    def summarize(
        self,
        top_n: int = 10,
        *,
        events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        events = self.read_events() if events is None else events
        total_raw = 0
        total_out = 0
        total_tokens_saved = 0
        cli_tokens_saved = 0
        disk_scan_tokens_saved = 0
        cache_hits = 0
        condensed_count = 0
        quick_reruns = 0
        bypasses = 0
        last_condensed_by_cmd: dict[tuple[str, str], float] = {}
        last_condensed_by_cwd: dict[str, float] = {}
        by_day: dict[str, dict[str, int]] = defaultdict(
            lambda: {"commands": 0, "raw_bytes": 0, "out_bytes": 0, "est_tokens_saved": 0}
        )
        by_cmd: dict[str, dict[str, int]] = defaultdict(
            lambda: {"count": 0, "raw_bytes": 0, "out_bytes": 0, "est_tokens_saved": 0}
        )

        for ev in events:
            raw_b = int(ev.get("raw_bytes", 0))
            out_b = int(ev.get("out_bytes", 0))
            saved_t = int(ev.get("est_tokens_saved", 0))
            cached = bool(ev.get("cached", False))
            strategy = str(ev.get("strategy", "")).strip()
            cmd = str(ev.get("cmd", "")).strip() or "(unknown)"
            cwd = str(ev.get("cwd", "")).strip()
            ts_str = str(ev.get("ts", ""))
            ts_sec = _parse_ts_seconds(ts_str)
            day = ts_str[:10] if len(ts_str) >= 10 else "unknown"

            total_raw += raw_b
            total_out += out_b
            total_tokens_saved += saved_t
            if strategy.startswith(_DISK_SCAN_PREFIXES):
                disk_scan_tokens_saved += saved_t
            else:
                cli_tokens_saved += saved_t
            if cached:
                cache_hits += 1

            is_condensed = out_b < raw_b and strategy not in {"bypass", "passthrough"} and not strategy.startswith("safe_mode")
            if is_condensed:
                condensed_count += 1

            if ts_sec is not None:
                if strategy == "bypass":
                    prev_cwd_ts = last_condensed_by_cwd.get(cwd)
                    if prev_cwd_ts is not None and 0.0 <= (ts_sec - prev_cwd_ts) <= 120.0:
                        bypasses += 1
                elif not cached:
                    prev_cmd_ts = last_condensed_by_cmd.get((cmd, cwd))
                    if prev_cmd_ts is not None and 0.0 <= (ts_sec - prev_cmd_ts) <= 120.0:
                        quick_reruns += 1

                if is_condensed:
                    last_condensed_by_cmd[(cmd, cwd)] = ts_sec
                    last_condensed_by_cwd[cwd] = ts_sec
            elif strategy == "bypass":
                bypasses += 1

            d = by_day[day]
            d["commands"] += 1
            d["raw_bytes"] += raw_b
            d["out_bytes"] += out_b
            d["est_tokens_saved"] += saved_t

            cmd_key = cmd if len(cmd) <= 80 else cmd[:79] + "…"
            c = by_cmd[cmd_key]
            c["count"] += 1
            c["raw_bytes"] += raw_b
            c["out_bytes"] += out_b
            c["est_tokens_saved"] += saved_t

        bytes_saved = max(0, total_raw - total_out)
        savings_pct = (bytes_saved / total_raw * 100.0) if total_raw > 0 else 0.0

        top_commands = sorted(
            ({"cmd": k, **v} for k, v in by_cmd.items()),
            key=lambda x: (x["est_tokens_saved"], x["raw_bytes"]),
            reverse=True,
        )[:top_n]

        daily = [
            {"day": day, **vals} for day, vals in sorted(by_day.items(), reverse=True)
        ]

        regret_total = quick_reruns + bypasses
        regret_rate = (regret_total / condensed_count * 100.0) if condensed_count > 0 else 0.0

        return {
            "total_commands": len(events),
            "cache_hits": cache_hits,
            "total_raw_bytes": total_raw,
            "total_out_bytes": total_out,
            "total_bytes_saved": bytes_saved,
            "savings_percent": round(savings_pct, 1),
            "total_est_tokens_saved": total_tokens_saved,
            "cli_est_tokens_saved": cli_tokens_saved,
            "disk_scan_est_tokens_saved": disk_scan_tokens_saved,
            "regret": {
                "quick_reruns": quick_reruns,
                "bypasses": bypasses,
                "total": regret_total,
                "rate_percent": round(regret_rate, 1),
            },
            "cost_estimate": estimate_cached_cost_usd(total_tokens_saved),
            "by_day": daily,
            "top_commands": top_commands,
        }


def format_stats_report(summary: dict[str, Any]) -> str:
    """Format ledger summary as a compact human-readable report."""
    if summary["total_commands"] == 0:
        return "frostbyte stats: no recorded executions yet."

    regret = summary.get("regret") or {}
    cost = summary.get("cost_estimate") or {}
    lines = [
        "AntigravityFrostByte Savings Summary",
        f"  Commands : {summary['total_commands']} (cache hits: {summary['cache_hits']})",
        f"  Bytes    : {summary['total_raw_bytes']} -> {summary['total_out_bytes']} "
        f"(saved {summary['total_bytes_saved']} bytes, {summary['savings_percent']}%)",
        f"  Tokens   : ~{summary['total_est_tokens_saved']} est. tokens saved",
    ]
    if summary.get("disk_scan_est_tokens_saved", 0) > 0:
        lines.append(
            f"             (CLI stdout/file: ~{summary.get('cli_est_tokens_saved', 0)}, "
            f"repo_map/refs disk-scan: ~{summary['disk_scan_est_tokens_saved']})"
        )
    lines.extend([
        f"  Est. USD : ${cost.get('cached_usd', 0.0):.4f} (prompt-cached) / ${cost.get('uncached_usd', 0.0):.4f} (uncached)",
        f"  Regret   : {regret.get('total', 0)} ({regret.get('rate_percent', 0.0)}%; "
        f"quick reruns: {regret.get('quick_reruns', 0)}, bypasses: {regret.get('bypasses', 0)})",
    ])
    if summary["by_day"]:
        lines.append("By day:")
        for row in summary["by_day"][:7]:
            lines.append(
                f"  {row['day']}: {row['commands']} cmds, "
                f"{row['raw_bytes']}->{row['out_bytes']} B, ~{row['est_tokens_saved']} tok saved"
            )
    if summary["top_commands"]:
        lines.append("Top commands:")
        for row in summary["top_commands"][:5]:
            lines.append(
                f"  [{row['count']}x] ~{row['est_tokens_saved']} tok | {row['cmd']}"
            )
    return "\n".join(lines)
