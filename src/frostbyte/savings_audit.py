"""Read-only savings and prompt-footprint audit for FrostByte data directory."""

from __future__ import annotations

import math
from pathlib import Path
import time
from typing import Any

from .cache_report import build_cache_report
from .condenser import condense as _condense_fn
from .config import Config, default_data_dir
from .cost_report import (
    BUDGET_CALLS_THRESHOLD,
    BUDGET_CHARS_THRESHOLD,
    CONTEXT_MAX_CHARS_THRESHOLD,
    CONTEXT_MAX_HOPS_THRESHOLD,
    CONTEXT_MAX_SLICES_THRESHOLD,
    TIMEOUT_SEC_THRESHOLD,
    build_cost_report,
)
from .epoch_report import build_epoch_report
from .ledger_report import build_ledger_report

DEFAULT_LIMIT = 10
VALID_CATEGORIES = ("condenser", "relay", "all")

EXIT_OK = 0
EXIT_WASTE = 1
EXIT_UNREADABLE = 2

_DEFAULT_CFG = Config(data_dir=Path("."))
CONDENSER_MAX_BYTES_THRESHOLD = int(_DEFAULT_CFG.max_bytes)
CONDENSER_DEFAULT_MAX_BYTES = int(_condense_fn.__defaults__[0]) if _condense_fn.__defaults__ else 2048
CONDENSER_MIN_SAVINGS_PCT = 10.0


def _utc_iso(ts: float | None) -> str:
    val = time.time() if ts is None else float(ts)
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(val))


def _finite_float(val: float, digits: int = 1) -> float:
    if not math.isfinite(val):
        return 0.0
    return round(float(val), digits)


def _audit_condenser(data_dir: Path, *, limit: int) -> dict[str, Any]:
    ledger_path = data_dir / "ledger.jsonl"
    mitm_dir = data_dir / "mitm"

    cli_rep = build_ledger_report(ledger_path, limit=None, top_n=limit)
    cache_rep = build_cache_report(data_dir=data_dir, top=limit)
    epoch_rep = build_epoch_report(mitm_dir, limit=limit)

    cli_entries = int(cli_rep.get("total_entries") or 0)
    cli_corrupt = int(cli_rep.get("corrupt_lines") or 0)
    cli_hits = int(cli_rep.get("cache_hits") or 0)
    cli_misses = max(0, cli_entries - cli_hits)
    cli_raw = int(cli_rep.get("total_raw_bytes") or 0)
    cli_out = int(cli_rep.get("total_out_bytes") or 0)
    cli_saved = int(cli_rep.get("total_bytes_saved") or 0)
    cli_pct = float(cli_rep.get("savings_percent") or 0.0)
    cli_tok = int(cli_rep.get("total_est_tokens_saved") or 0)

    cache_summary = cache_rep.get("summary") or {}
    cache_payload_saved = int(cache_summary.get("total_bytes_saved") or 0)

    mitm_summary = epoch_rep.get("summary") or {}
    mitm_savings = epoch_rep.get("savings") or {}
    mitm_frozen = epoch_rep.get("frozen_prefixes") or {}
    mitm_ledger_file = (epoch_rep.get("files") or {}).get("ledger.jsonl") or {}
    mitm_valid = int(mitm_ledger_file.get("valid_entries") or 0)
    mitm_corrupt = int(mitm_ledger_file.get("corrupt_lines") or 0)
    mitm_frozen_hits = int(mitm_frozen.get("ledger_frozen_hits") or 0)
    mitm_frozen_misses = max(0, mitm_valid - mitm_frozen_hits)
    mitm_chars_saved = int(mitm_savings.get("ledger_chars_saved") or 0)
    mitm_compact_saved = int(mitm_savings.get("ledger_compact_chars_saved") or 0)
    mitm_prefix_saved = int(mitm_savings.get("ledger_prefix_saved_chars") or 0)
    mitm_frozen_saved = int(mitm_savings.get("frozen_prefixes_chars_saved") or 0)
    mitm_chars_not_resent = mitm_chars_saved + mitm_prefix_saved + mitm_frozen_saved

    # Note: CLI ledger tracks UTF-8 bytes; MITM ledger tracks chars.
    # Keep both distinct and provide combined estimate for bytes/chars not re-sent.
    est_bytes_not_resent = cli_saved + mitm_chars_not_resent

    unreadable_reasons: list[str] = []
    if cli_rep.get("status") == "unreadable":
        unreadable_reasons.append(str(cli_rep.get("error") or "cli ledger unreadable"))
    elif cli_entries == 0 and cli_corrupt > 0:
        unreadable_reasons.append(f"cli ledger has {cli_corrupt} corrupt lines and 0 valid entries")

    if mitm_ledger_file.get("present") and mitm_valid == 0 and mitm_corrupt > 0:
        unreadable_reasons.append(f"mitm ledger has {mitm_corrupt} corrupt lines and 0 valid entries")

    if mitm_dir.exists() and not mitm_dir.is_dir():
        unreadable_reasons.append(f"mitm path is not a directory: {mitm_dir}")

    waste_reasons: list[str] = []
    if cli_raw > CONDENSER_MAX_BYTES_THRESHOLD and cli_pct < CONDENSER_MIN_SAVINGS_PCT:
        waste_reasons.append(
            f"cli condensation savings {cli_pct:.1f}% < {CONDENSER_MIN_SAVINGS_PCT:.1f}% "
            f"(raw_bytes={cli_raw} > max_bytes={CONDENSER_MAX_BYTES_THRESHOLD})"
        )
    if cli_out > cli_raw:
        waste_reasons.append(f"cli out_bytes ({cli_out}) > raw_bytes ({cli_raw})")

    return {
        "thresholds": {
            "condenser_max_bytes": CONDENSER_MAX_BYTES_THRESHOLD,
            "condenser_default_max_bytes": CONDENSER_DEFAULT_MAX_BYTES,
            "min_savings_pct_when_above_max_bytes": CONDENSER_MIN_SAVINGS_PCT,
        },
        "cli_ledger": {
            "path": str(ledger_path),
            "exists": bool(cli_rep.get("exists")),
            "status": str(cli_rep.get("status") or "missing"),
            "unit": "bytes",
            "entries": cli_entries,
            "corrupt_lines": cli_corrupt,
            "incomplete_tail_line": bool(cli_rep.get("incomplete_tail_line")),
            "cache_hits": cli_hits,
            "cache_misses": cli_misses,
            "cache_hit_rate_pct": _finite_float((cli_hits / cli_entries) * 100.0, 1) if cli_entries > 0 else 0.0,
            "raw_bytes": cli_raw,
            "out_bytes": cli_out,
            "bytes_saved": cli_saved,
            "savings_percent": _finite_float(cli_pct, 1),
            "est_tokens_saved": cli_tok,
            "top_commands": list(cli_rep.get("top_commands") or [])[:limit],
        },
        "command_cache": {
            "cache_dir": str(data_dir / "cache"),
            "unit": "bytes",
            "entries": int(cache_summary.get("total_entries") or 0),
            "live_entries": int(cache_summary.get("live_entries") or 0),
            "expired_entries": int(cache_summary.get("expired_entries") or 0),
            "corrupt_entries": int(cache_summary.get("corrupt_entries") or 0),
            "partial_entries": int(cache_summary.get("partial_entries") or 0),
            "raw_bytes": int(cache_summary.get("total_raw_bytes") or 0),
            "out_bytes": int(cache_summary.get("total_out_bytes") or 0),
            "bytes_saved": cache_payload_saved,
        },
        "mitm_condensation": {
            "mitm_dir": str(mitm_dir),
            "present": bool(mitm_ledger_file.get("present")),
            "unit": "chars",
            "entries": mitm_valid,
            "corrupt_lines": mitm_corrupt,
            "compaction_events": int(mitm_summary.get("ledger_compaction_events") or 0),
            "frozen_hits": mitm_frozen_hits,
            "frozen_misses": mitm_frozen_misses,
            "chars_saved": mitm_chars_saved,
            "compact_chars_saved": mitm_compact_saved,
            "prefix_saved_chars": mitm_prefix_saved,
            "frozen_prefix_saved_chars": mitm_frozen_saved,
            "frozen_prefix_hits": int(mitm_frozen.get("entry_count") or 0),
            "chars_not_resent_est": mitm_chars_not_resent,
        },
        "totals": {
            "total_cache_hits": cli_hits + mitm_frozen_hits,
            "total_cache_misses": cli_misses + mitm_frozen_misses,
            "cli_bytes_not_resent": cli_saved,
            "mitm_chars_not_resent": mitm_chars_not_resent,
            "est_bytes_not_resent": est_bytes_not_resent,
        },
        "unreadable_reasons": unreadable_reasons,
        "waste_reasons": waste_reasons,
    }


def _audit_relay(data_dir: Path, *, limit: int) -> dict[str, Any]:
    collab_dir = data_dir / "collab"
    cost_rep = build_cost_report(data_dir=data_dir, limit=limit)

    sessions = list(cost_rep.get("sessions") or [])
    sessions_scanned = int(cost_rep.get("sessions_scanned") or 0)
    corrupt_boards = int(cost_rep.get("corrupt_boards") or 0)
    total_calls = int(cost_rep.get("total_calls") or 0)
    total_turn_chars = int(cost_rep.get("total_turn_chars") or 0)
    total_context_chars = int(cost_rep.get("total_context_chars") or 0)
    totals_by_part = dict(cost_rep.get("totals_by_part") or {})
    totals_pct = dict(cost_rep.get("totals_pct") or {})

    per_turn_avg_by_part = {
        k: _finite_float(int(v) / total_calls, 1) if total_calls > 0 else 0.0
        for k, v in totals_by_part.items()
    }
    avg_turn_chars_per_call = _finite_float(total_turn_chars / total_calls, 1) if total_calls > 0 else 0.0

    unreadable_reasons: list[str] = []
    if collab_dir.exists() and not collab_dir.is_dir():
        unreadable_reasons.append(f"collab path is not a directory: {collab_dir}")
    elif sessions_scanned > 0 and corrupt_boards == sessions_scanned:
        unreadable_reasons.append(f"all {corrupt_boards} scanned collab boards are corrupt")

    waste_reasons: list[str] = []
    for s in sessions:
        if s.get("degraded"):
            sk = s.get("session_key")
            st = s.get("status")
            calls = int(s.get("provider_calls") or 0)
            tchars = int(s.get("turn_chars") or 0)
            cchars = int(s.get("context_chars") or 0)
            waste_reasons.append(
                f"session {sk} [{st}]: calls={calls}/{BUDGET_CALLS_THRESHOLD}, "
                f"turn_chars={tchars}/{BUDGET_CHARS_THRESHOLD}, "
                f"context_chars={cchars}/{CONTEXT_MAX_CHARS_THRESHOLD}"
            )

    return {
        "collab_dir": str(collab_dir),
        "collab_dir_exists": bool(cost_rep.get("collab_dir_exists")),
        "unit": "chars",
        "thresholds": {
            "budget_calls": BUDGET_CALLS_THRESHOLD,
            "budget_chars": BUDGET_CHARS_THRESHOLD,
            "timeout_sec": TIMEOUT_SEC_THRESHOLD,
            "context_max_hops": CONTEXT_MAX_HOPS_THRESHOLD,
            "context_max_chars": CONTEXT_MAX_CHARS_THRESHOLD,
            "context_max_slices": CONTEXT_MAX_SLICES_THRESHOLD,
        },
        "total_sessions": int(cost_rep.get("total_sessions") or 0),
        "sessions_scanned": sessions_scanned,
        "corrupt_boards": corrupt_boards,
        "corrupt_transcript_lines": int(cost_rep.get("corrupt_transcript_lines") or 0),
        "total_calls": total_calls,
        "total_turn_chars": total_turn_chars,
        "total_context_chars": total_context_chars,
        "avg_turn_chars_per_call": avg_turn_chars_per_call,
        "totals_by_part": totals_by_part,
        "per_turn_avg_by_part": per_turn_avg_by_part,
        "totals_pct": totals_pct,
        "largest_part": str(cost_rep.get("largest_part") or "none"),
        "sessions": sessions,
        "unreadable_reasons": unreadable_reasons,
        "waste_reasons": waste_reasons,
    }


def build_savings_audit(
    *,
    data_dir: Path | str | None = None,
    limit: int = DEFAULT_LIMIT,
    category: str = "all",
    now: float | None = None,
) -> dict[str, Any]:
    """Build a strictly read-only audit of condensation savings and Web Relay prompt footprint."""
    if int(limit) <= 0:
        raise ValueError("--limit must be >= 1")
    cat = str(category or "all").strip().lower()
    if cat not in VALID_CATEGORIES:
        raise ValueError(f"--category must be one of {VALID_CATEGORIES}")

    base_dir = Path(data_dir).expanduser() if data_dir is not None else default_data_dir()
    data_dir_exists = base_dir.is_dir()

    unreadable_reasons: list[str] = []
    waste_reasons: list[str] = []

    if not base_dir.exists():
        unreadable_reasons.append(f"data_dir does not exist: {base_dir}")
    elif not data_dir_exists:
        unreadable_reasons.append(f"data_dir is not a directory: {base_dir}")

    condenser_sec: dict[str, Any] | None = None
    relay_sec: dict[str, Any] | None = None

    if data_dir_exists:
        if cat in ("condenser", "all"):
            condenser_sec = _audit_condenser(base_dir, limit=int(limit))
            unreadable_reasons.extend(condenser_sec.get("unreadable_reasons") or [])
            waste_reasons.extend(condenser_sec.get("waste_reasons") or [])
        if cat in ("relay", "all"):
            relay_sec = _audit_relay(base_dir, limit=int(limit))
            unreadable_reasons.extend(relay_sec.get("unreadable_reasons") or [])
            waste_reasons.extend(relay_sec.get("waste_reasons") or [])

    if unreadable_reasons:
        exit_code = EXIT_UNREADABLE
        status = "unreadable"
    elif waste_reasons:
        exit_code = EXIT_WASTE
        status = "waste_above_threshold"
    else:
        exit_code = EXIT_OK
        status = "ok"

    return {
        "generated_at": _utc_iso(now),
        "data_dir": str(base_dir),
        "data_dir_exists": data_dir_exists,
        "category": cat,
        "limit": int(limit),
        "status": status,
        "exit_code": exit_code,
        "unreadable_reasons": unreadable_reasons,
        "waste_reasons": waste_reasons,
        "condenser": condenser_sec,
        "relay": relay_sec,
    }


def format_savings_audit(report: dict[str, Any]) -> str:
    """Format savings-audit report as concise plain-text summary."""
    lines = [
        f"FrostByte Savings Audit [{report.get('status', 'unknown')}] (read-only)",
        f"Data dir: {report.get('data_dir', '-')} | category={report.get('category', 'all')} | limit={report.get('limit', DEFAULT_LIMIT)}",
    ]

    if not report.get("data_dir_exists"):
        lines.append("Data dir missing or unreadable.")
        return "\n".join(lines)

    cond = report.get("condenser")
    if isinstance(cond, dict):
        cli = cond.get("cli_ledger") or {}
        cache = cond.get("command_cache") or {}
        mitm = cond.get("mitm_condensation") or {}
        totals = cond.get("totals") or {}
        lines.append(
            "Condenser (CLI ledger, bytes): "
            f"entries={cli.get('entries', 0)} (corrupt={cli.get('corrupt_lines', 0)}) | "
            f"cache_hits={cli.get('cache_hits', 0)} misses={cli.get('cache_misses', 0)} ({cli.get('cache_hit_rate_pct', 0.0)}%) | "
            f"raw={cli.get('raw_bytes', 0):,} B -> out={cli.get('out_bytes', 0):,} B "
            f"(saved {cli.get('bytes_saved', 0):,} B, {cli.get('savings_percent', 0.0)}%, ~{cli.get('est_tokens_saved', 0):,} tok)"
        )
        lines.append(
            "Condenser (Layer-1 cache, bytes): "
            f"entries={cache.get('entries', 0)} (live={cache.get('live_entries', 0)}, expired={cache.get('expired_entries', 0)}) | "
            f"saved={cache.get('bytes_saved', 0):,} B"
        )
        lines.append(
            "Condenser (MITM, chars): "
            f"entries={mitm.get('entries', 0)} (corrupt={mitm.get('corrupt_lines', 0)}) | "
            f"frozen_hits={mitm.get('frozen_hits', 0)} misses={mitm.get('frozen_misses', 0)} | "
            f"saved={mitm.get('chars_saved', 0):,} chars + prefix={mitm.get('prefix_saved_chars', 0):,} chars "
            f"+ frozen={mitm.get('frozen_prefix_saved_chars', 0):,} chars"
        )
        lines.append(
            f"Estimated not re-sent: {totals.get('est_bytes_not_resent', 0):,} "
            f"(cli={totals.get('cli_bytes_not_resent', 0):,} B, mitm={totals.get('mitm_chars_not_resent', 0):,} chars)"
        )

    relay = report.get("relay")
    if isinstance(relay, dict):
        totals = relay.get("totals_by_part") or {}
        per_turn = relay.get("per_turn_avg_by_part") or {}
        pcts = relay.get("totals_pct") or {}
        lines.append(
            "Relay Footprint (chars): "
            f"sessions={relay.get('sessions_scanned', 0)}/{relay.get('total_sessions', 0)} | "
            f"calls={relay.get('total_calls', 0)} | "
            f"avg_turn={relay.get('avg_turn_chars_per_call', 0.0):,.1f} chars/call | "
            f"largest={relay.get('largest_part', 'none')}"
        )
        lines.append(
            "  Parts total (per-call avg): "
            f"packet={totals.get('initial_packet_chars', 0):,} ({per_turn.get('initial_packet_chars', 0.0):,.1f}/call, {pcts.get('initial_packet_chars', 0.0)}%), "
            f"repo_map={totals.get('repo_map_chars', 0):,} ({per_turn.get('repo_map_chars', 0.0):,.1f}/call, {pcts.get('repo_map_chars', 0.0)}%), "
            f"delta={totals.get('delta_turn_chars', 0):,} ({per_turn.get('delta_turn_chars', 0.0):,.1f}/call, {pcts.get('delta_turn_chars', 0.0)}%), "
            f"context_slices={totals.get('context_slices_chars', 0):,} ({per_turn.get('context_slices_chars', 0.0):,.1f}/call, {pcts.get('context_slices_chars', 0.0)}%)"
        )

    for reason in report.get("unreadable_reasons") or []:
        lines.append(f"  [UNREADABLE] {reason}")
    for reason in report.get("waste_reasons") or []:
        lines.append(f"  [WASTE] {reason}")

    return "\n".join(lines)
