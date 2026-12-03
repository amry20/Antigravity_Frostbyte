"""JSONL token-savings ledger and stats aggregator for AntigravityFrostByte."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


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

    def summarize(self, top_n: int = 10) -> dict[str, Any]:
        events = self.read_events()
        total_raw = 0
        total_out = 0
        total_tokens_saved = 0
        cache_hits = 0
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
            cmd = str(ev.get("cmd", "")).strip() or "(unknown)"
            ts_str = str(ev.get("ts", ""))
            day = ts_str[:10] if len(ts_str) >= 10 else "unknown"

            total_raw += raw_b
            total_out += out_b
            total_tokens_saved += saved_t
            if cached:
                cache_hits += 1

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

        return {
            "total_commands": len(events),
            "cache_hits": cache_hits,
            "total_raw_bytes": total_raw,
            "total_out_bytes": total_out,
            "total_bytes_saved": bytes_saved,
            "savings_percent": round(savings_pct, 1),
            "total_est_tokens_saved": total_tokens_saved,
            "by_day": daily,
            "top_commands": top_commands,
        }


def format_stats_report(summary: dict[str, Any]) -> str:
    """Format ledger summary as a compact human-readable report."""
    if summary["total_commands"] == 0:
        return "frostbyte stats: no recorded executions yet."

    lines = [
        "AntigravityFrostByte Savings Summary",
        f"  Commands : {summary['total_commands']} (cache hits: {summary['cache_hits']})",
        f"  Bytes    : {summary['total_raw_bytes']} -> {summary['total_out_bytes']} "
        f"(saved {summary['total_bytes_saved']} bytes, {summary['savings_percent']}%)",
        f"  Tokens   : ~{summary['total_est_tokens_saved']} est. tokens saved",
    ]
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
