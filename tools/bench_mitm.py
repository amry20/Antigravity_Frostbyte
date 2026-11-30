"""Offline replay benchmark for MITM PrefixRewriter on Antigravity transcript.jsonl.

Usage:
    python tools/bench_mitm.py <path-to-transcript.jsonl> [--mode baseline|v1|compare]
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from frozenbyte import condenser
from frozenbyte.mitm_summarizer import (
    DEFAULT_EXTEND_MIN,
    DEFAULT_MIN_CHARS,
    DEFAULT_MIN_MESSAGES,
    DEFAULT_READ_RESPONSE_BUDGET,
    DEFAULT_RESPONSE_BUDGET,
    DEFAULT_TAIL_KEEP,
    DEFAULT_TEXT_THRESHOLD,
    FrozenPrefixStore,
    PrefixRewriter,
    _READ_TOOL_NAMES,
    _dumps,
)


def _legacy_condense(text: str, budget: int) -> str:
    """Pre-V1 baseline: condenser.condense() stripping [frozenbyte:...] header."""
    lines = condenser.condense(text, max_bytes=budget).text.splitlines()
    if lines and lines[0].startswith("[frozenbyte:"):
        lines = lines[1:]
    out = "\n".join(lines).strip()
    if len(out) > budget:
        return out[: max(0, budget - 1)] + "…"
    return out


def load_transcript_records(path: Path, *, use_full: bool = True) -> list[dict[str, Any]]:
    """Load transcript.jsonl, merging truncated records from transcript_full.jsonl if available."""
    full_by_step: dict[int, dict[str, Any]] = {}
    full_path = path.with_name("transcript_full.jsonl")
    if use_full and full_path.is_file():
        for line in full_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and "step_index" in rec:
                full_by_step[int(rec["step_index"])] = rec

    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("truncated_fields") and "step_index" in rec:
            full_rec = full_by_step.get(int(rec["step_index"]))
            if full_rec is not None:
                rec = full_rec
        records.append(rec)
    return records


def build_replay_snapshots(records: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Construct incremental Gemini `contents` snapshots at each PLANNER_RESPONSE step."""
    history: list[dict[str, Any]] = []
    snapshots: list[list[dict[str, Any]]] = []
    pending_tools: list[str] = []

    for rec in records:
        rtype = rec.get("type")
        if rtype == "USER_INPUT":
            text = rec.get("content") or ""
            if isinstance(text, str) and text:
                history.append({"role": "user", "parts": [{"text": text}]})
            pending_tools.clear()
        elif rtype == "PLANNER_RESPONSE":
            # Snapshot right before model generates this response
            if history:
                snapshots.append(list(history))
            parts: list[dict[str, Any]] = []
            thinking = rec.get("thinking")
            if isinstance(thinking, str) and thinking:
                parts.append({"text": thinking, "thought": True})
            content = rec.get("content")
            if isinstance(content, str) and content:
                parts.append({"text": content})
            tool_calls = rec.get("tool_calls") or []
            pending_tools = []
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "tool")
                    pending_tools.append(tname)
                    parts.append({"functionCall": {"name": tname, "args": tc.get("args") or {}}})
            if parts:
                history.append({"role": "model", "parts": parts})
        elif rtype == "GENERIC":
            tname = pending_tools.pop(0) if pending_tools else "generic_tool"
            content = rec.get("content")
            output = content if isinstance(content, str) else _dumps(content)
            history.append(
                {
                    "role": "user",
                    "parts": [{"functionResponse": {"name": tname, "response": {"output": output}}}],
                }
            )
    return snapshots


def _classify_category(contents: list[dict[str, Any]]) -> dict[str, int]:
    """Measure character totals across categories: read_tools, log_and_cli, model_text."""
    totals = {"read_tools": 0, "log_and_cli": 0, "model_text": 0}
    for msg in contents:
        for p in msg.get("parts") or []:
            if not isinstance(p, dict):
                continue
            fr = p.get("functionResponse")
            if isinstance(fr, dict):
                name = str(fr.get("name") or "")
                resp = fr.get("response")
                rendered = resp if isinstance(resp, str) else _dumps(resp)
                if name in _READ_TOOL_NAMES:
                    totals["read_tools"] += len(rendered)
                else:
                    totals["log_and_cli"] += len(rendered)
            elif isinstance(p.get("text"), str) and not p.get("thought"):
                totals["model_text"] += len(p["text"])
    return totals


def run_benchmark(snapshots: list[list[dict[str, Any]]], *, mode: str) -> dict[str, Any]:
    condense_fn = _legacy_condense if mode == "baseline" else None
    latencies_ms: list[float] = []
    stats_counts = defaultdict(int)
    raw_wire_total = 0
    out_wire_total = 0

    raw_cats = {"read_tools": 0, "log_and_cli": 0, "model_text": 0}
    out_cats = {"read_tools": 0, "log_and_cli": 0, "model_text": 0}

    with tempfile.TemporaryDirectory() as tmp:
        rewriter = PrefixRewriter(
            FrozenPrefixStore(Path(tmp) / "frozen.json"),
            tail_keep=DEFAULT_TAIL_KEEP,
            min_messages=DEFAULT_MIN_MESSAGES,
            min_chars=DEFAULT_MIN_CHARS,
            extend_min=DEFAULT_EXTEND_MIN,
            text_threshold=DEFAULT_TEXT_THRESHOLD,
            response_budget=DEFAULT_RESPONSE_BUDGET,
            condense_fn=condense_fn,
        )
        last_raw: list[dict[str, Any]] = []
        last_out: list[dict[str, Any]] = []
        for snap in snapshots:
            raw_len = len(_dumps(snap))
            t0 = time.perf_counter()
            res = rewriter.apply(snap)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(dt_ms)

            out_contents = res["contents"]
            out_len = len(_dumps(out_contents))
            raw_wire_total += raw_len
            out_wire_total += out_len

            if res.get("skipped"):
                stats_counts["skipped"] += 1
            elif res.get("fresh"):
                stats_counts["fresh"] += 1
            elif res.get("extended"):
                stats_counts["extended"] += 1
            else:
                stats_counts["frozen_hits"] += 1

            last_raw = snap
            last_out = out_contents

        # Measure per-category reduction on the final full conversation state (excluding tail)
        boundary = max(0, len(last_raw) - DEFAULT_TAIL_KEEP)
        raw_cats = _classify_category(last_raw[:boundary])
        out_cats = _classify_category(last_out[:boundary])

    lat_sorted = sorted(latencies_ms)
    n_lat = len(lat_sorted)
    p50 = lat_sorted[n_lat // 2] if n_lat else 0.0
    p95 = lat_sorted[min(n_lat - 1, int(n_lat * 0.95))] if n_lat else 0.0
    pmax = lat_sorted[-1] if n_lat else 0.0

    def _pct(r: int, o: int) -> float:
        return round(((r - o) / r) * 100.0, 1) if r > 0 else 0.0

    log_raw = raw_cats["log_and_cli"] + raw_cats["model_text"]
    log_out = out_cats["log_and_cli"] + out_cats["model_text"]

    return {
        "mode": mode,
        "requests": len(snapshots),
        "fresh": stats_counts["fresh"],
        "extended": stats_counts["extended"],
        "frozen_hits": stats_counts["frozen_hits"],
        "skipped": stats_counts["skipped"],
        "wire_raw_chars": raw_wire_total,
        "wire_out_chars": out_wire_total,
        "wire_reduction_pct": _pct(raw_wire_total, out_wire_total),
        "head_raw_cats": raw_cats,
        "head_out_cats": out_cats,
        "log_and_text_reduction_pct": _pct(log_raw, log_out),
        "read_tools_reduction_pct": _pct(raw_cats["read_tools"], out_cats["read_tools"]),
        "p50_ms": round(p50, 2),
        "p95_ms": round(p95, 2),
        "max_ms": round(pmax, 2),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark MITM PrefixRewriter on transcript.jsonl")
    parser.add_argument("transcript", type=Path, help="Path to transcript.jsonl")
    parser.add_argument("--mode", choices=["baseline", "v1", "compare"], default="compare")
    parser.add_argument("--no-full", action="store_true", help="Do not merge transcript_full.jsonl")
    args = parser.parse_args(argv)

    records = load_transcript_records(args.transcript, use_full=not args.no_full)
    snapshots = build_replay_snapshots(records)
    print(f"Transcript: {args.transcript.name} | records={len(records)} | snapshots={len(snapshots)}")

    modes = ["baseline", "v1"] if args.mode == "compare" else [args.mode]
    for m in modes:
        res = run_benchmark(snapshots, mode=m)
        print(f"\n[{res['mode'].upper()}] reqs={res['requests']} fresh={res['fresh']} ext={res['extended']} frozen={res['frozen_hits']} skip={res['skipped']}")
        print(f"  Wire chars   : {res['wire_raw_chars']:,} -> {res['wire_out_chars']:,} (-{res['wire_reduction_pct']}%)")
        rc, oc = res["head_raw_cats"], res["head_out_cats"]
        print(f"  Log/CLI/Text : {rc['log_and_cli'] + rc['model_text']:,} -> {oc['log_and_cli'] + oc['model_text']:,} (-{res['log_and_text_reduction_pct']}%) [log={rc['log_and_cli']}->{oc['log_and_cli']}, text={rc['model_text']}->{oc['model_text']}]")
        print(f"  Read tools   : {rc['read_tools']:,} -> {oc['read_tools']:,} (-{res['read_tools_reduction_pct']}%) [budget={DEFAULT_READ_RESPONSE_BUDGET}]")
        print(f"  Latency (ms) : p50={res['p50_ms']}ms | p95={res['p95_ms']}ms | max={res['max_ms']}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
