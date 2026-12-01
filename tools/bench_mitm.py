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

from frostbyte import condenser
from frostbyte.mitm_summarizer import (
    DEFAULT_COMPACT_MIN_CHARS,
    DEFAULT_COMPACT_MIN_MESSAGES,
    DEFAULT_COMPACT_SUMMARY_BUDGET,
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
    measure_contents_breakdown,
)


def _legacy_condense(text: str, budget: int) -> str:
    """Pre-V1 baseline: condenser.condense() stripping [frostbyte:...] header."""
    lines = condenser.condense(text, max_bytes=budget).text.splitlines()
    if lines and lines[0].startswith("[frostbyte:"):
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


def generate_synthetic_snapshots(num_turns: int = 120) -> list[list[dict[str, Any]]]:
    """Generate realistic multi-turn Gemini histories with ~3KB thoughtSignatures and noisy tool outputs."""
    history: list[dict[str, Any]] = []
    snapshots: list[list[dict[str, Any]]] = []
    sig_blob = "sig_" + ("A1b2C3d4" * 380)  # ~3,044 chars per thoughtSignature
    noisy_cmd_lines = "\n".join(f"[{i:03d}] Compiling module_part_{i}.py ... ok (0.12s)" for i in range(60))
    noisy_cmd_out = f"{noisy_cmd_lines}\nPASSED 64 tests in 1.42s\n"
    code_body = "\n".join(f"def helper_{i}(x: int) -> int:\n    return x + {i}" for i in range(40))

    step = 0
    while len(snapshots) < num_turns:
        cycle = step // 5
        phase = step % 5
        if phase == 0:
            history.append({
                "role": "user",
                "parts": [{"text": f"Task cycle {cycle}: inspect src/mod_{cycle}.py, patch helper logic, and verify tests."}],
            })
            snapshots.append(list(history))
        elif phase == 1:
            history.append({
                "role": "model",
                "parts": [
                    {"text": f"Thinking about cycle {cycle} read step.", "thought": True, "thoughtSignature": sig_blob},
                    {"functionCall": {"id": f"call_{step}", "name": "read_file", "args": {"Path": f"src/mod_{cycle % 8}.py"}}},
                ],
            })
            history.append({
                "role": "user",
                "parts": [{"functionResponse": {"id": f"call_{step}", "name": "read_file", "response": {"output": code_body}}}],
            })
            snapshots.append(list(history))
        elif phase == 2:
            history.append({
                "role": "model",
                "parts": [
                    {"text": f"Applying edit for cycle {cycle}.", "thought": True, "thoughtSignature": sig_blob},
                    {
                        "functionCall": {
                            "id": f"call_{step}",
                            "name": "edit_file",
                            "args": {
                                "Path": f"src/mod_{cycle % 8}.py",
                                "Target": "return x + 1",
                                "Replacement": f"return x + {cycle + 2}",
                            },
                        }
                    },
                ],
            })
            history.append({
                "role": "user",
                "parts": [{"functionResponse": {"id": f"call_{step}", "name": "edit_file", "response": {"output": "Edited ok"}}}],
            })
            snapshots.append(list(history))
        elif phase == 3:
            history.append({
                "role": "model",
                "parts": [
                    {"text": f"Running pytest for cycle {cycle}.", "thought": True, "thoughtSignature": sig_blob},
                    {"functionCall": {"id": f"call_{step}", "name": "run_command", "args": {"CommandLine": f"pytest tests/test_mod_{cycle % 8}.py -q"}}},
                ],
            })
            history.append({
                "role": "user",
                "parts": [{"functionResponse": {"id": f"call_{step}", "name": "run_command", "response": {"output": noisy_cmd_out}}}],
            })
            snapshots.append(list(history))
        else:
            history.append({
                "role": "model",
                "parts": [{"text": f"Cycle {cycle} complete: updated src/mod_{cycle % 8}.py and verified 64 tests pass."}],
            })
        step += 1

    return snapshots


def verify_protocol_invariants(contents: list[Any], *, compacted: bool) -> list[str]:
    """Check strict Gemini wire invariants (alternation, pairing, and clean compaction boundary)."""
    violations: list[str] = []
    if not contents:
        return ["empty contents"]

    seen_calls: list[str] = []
    for idx, msg in enumerate(contents):
        if not isinstance(msg, dict) or msg.get("role") not in {"user", "model"}:
            violations.append(f"msg[{idx}] invalid role")
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list) or not parts:
            violations.append(f"msg[{idx}] missing parts")
            continue
        for p in parts:
            if not isinstance(p, dict):
                violations.append(f"msg[{idx}] non-dict part")
                continue
            fc = p.get("functionCall")
            if isinstance(fc, dict):
                seen_calls.append(str(fc.get("name") or ""))
            fr = p.get("functionResponse")
            if isinstance(fr, dict):
                fname = str(fr.get("name") or "")
                if fname not in seen_calls:
                    violations.append(f"msg[{idx}] orphan functionResponse:{fname}")
                else:
                    seen_calls.remove(fname)

    if compacted:
        if len(contents) < 3:
            violations.append(f"compacted history too short: {len(contents)}")
            return violations
        for idx, expected_role in ((0, "user"), (1, "model"), (2, "user")):
            if contents[idx].get("role") != expected_role:
                violations.append(f"compacted msg[{idx}] role={contents[idx].get('role')} != {expected_role}")
        for idx in (0, 1):
            for p in contents[idx].get("parts") or []:
                if not isinstance(p, dict):
                    continue
                if "thoughtSignature" in p or "thought_signature" in p:
                    violations.append(f"compacted msg[{idx}] retained thoughtSignature")
                if "functionCall" in p or "functionResponse" in p:
                    violations.append(f"compacted msg[{idx}] contains tool call/response")
    return violations


def _eval_variant(snapshots: list[list[dict[str, Any]]], *, auto_compact: bool) -> dict[str, Any]:
    latencies_ms: list[float] = []
    violations: list[str] = []
    prev_wire: list[str] = []
    prev_cached = 0
    total_prompt = total_cached = total_uncached = cache_cliffs = 0
    raw_wire_total = out_wire_total = 0
    sig_raw_total = sig_out_total = 0
    compactions = 0
    system_tokens = 16_000

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        rewriter = PrefixRewriter(
            FrozenPrefixStore(tmp_path / "frozen.json"),
            compact_store=FrozenPrefixStore(tmp_path / "compact.json", max_entries=32),
        )
        for snap_idx, snap in enumerate(snapshots):
            raw_bd = measure_contents_breakdown(snap)
            raw_wire_total += raw_bd["total_chars"]
            sig_raw_total += raw_bd["thought_signature_chars"]

            t0 = time.perf_counter()
            res = rewriter.apply(
                snap,
                auto_compact=auto_compact,
                model="gemini-4-neon",
                context_config_hash="bench_cfg_v2",
                compact_min_messages=DEFAULT_COMPACT_MIN_MESSAGES,
                compact_min_chars=DEFAULT_COMPACT_MIN_CHARS,
                compact_summary_budget=DEFAULT_COMPACT_SUMMARY_BUDGET,
            )
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            out_contents = res["contents"]
            out_bd = measure_contents_breakdown(out_contents)
            out_wire_total += out_bd["total_chars"]
            sig_out_total += out_bd["thought_signature_chars"]
            if res.get("compact_fresh") or res.get("compact_extended"):
                compactions += 1

            v = verify_protocol_invariants(out_contents, compacted=bool(res.get("compacted")))
            if v:
                violations.extend(f"snap[{snap_idx}]: {item}" for item in v)

            cur_wire = [_dumps(m) for m in out_contents]
            lcp_chars = 0
            for a, b in zip(prev_wire, cur_wire):
                if a != b:
                    break
                lcp_chars += len(a)
            prompt_tok = system_tokens + out_bd["total_chars"] // 4
            cached_tok = (system_tokens + lcp_chars // 4) if prev_wire else 0
            cached_tok = min(cached_tok, prompt_tok)
            uncached_tok = max(0, prompt_tok - cached_tok)
            if prev_cached >= 10_000 and cached_tok < int(prev_cached * 0.7):
                cache_cliffs += 1
            if cached_tok > 0:
                prev_cached = cached_tok
            prev_wire = cur_wire
            total_prompt += prompt_tok
            total_cached += cached_tok
            total_uncached += uncached_tok

    lat_sorted = sorted(latencies_ms)
    p95 = lat_sorted[min(len(lat_sorted) - 1, int(len(lat_sorted) * 0.95))] if lat_sorted else 0.0
    return {
        "label": "AUTO-COMPACT V2" if auto_compact else "V1.5 + TAIL",
        "requests": len(snapshots),
        "compactions": compactions,
        "wire_raw_chars": raw_wire_total,
        "wire_out_chars": out_wire_total,
        "sig_raw_chars": sig_raw_total,
        "sig_out_chars": sig_out_total,
        "sig_out_share_pct": round((sig_out_total / out_wire_total) * 100.0, 1) if out_wire_total else 0.0,
        "prompt_tokens": total_prompt,
        "cached_tokens": total_cached,
        "uncached_tokens": total_uncached,
        "cache_hit_pct": round((total_cached / total_prompt) * 100.0, 1) if total_prompt else 0.0,
        "cache_cliffs": cache_cliffs,
        "eff_d10": int(total_uncached + 0.10 * total_cached),
        "eff_d25": int(total_uncached + 0.25 * total_cached),
        "p95_ms": round(p95, 2),
        "violations": violations,
    }


def run_compact_compare(snapshots: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Run shadow replay comparing V1.5+Tail against opt-in Auto-Compact V2."""
    return [
        _eval_variant(snapshots, auto_compact=False),
        _eval_variant(snapshots, auto_compact=True),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark MITM PrefixRewriter on transcript.jsonl")
    parser.add_argument("transcript", nargs="?", type=Path, help="Path to transcript.jsonl (optional for --mode compact-compare)")
    parser.add_argument("--mode", choices=["baseline", "v1", "compare", "compact-compare"], default="compare")
    parser.add_argument("--synthetic-turns", type=int, default=120, help="Synthetic turns for compact-compare when no transcript is given")
    parser.add_argument("--no-full", action="store_true", help="Do not merge transcript_full.jsonl")
    args = parser.parse_args(argv)

    if args.mode == "compact-compare":
        if args.transcript is not None:
            records = load_transcript_records(args.transcript, use_full=not args.no_full)
            snapshots = build_replay_snapshots(records)
            source = f"{args.transcript.name} (records={len(records)}, snapshots={len(snapshots)})"
        else:
            snapshots = generate_synthetic_snapshots(args.synthetic_turns)
            final_bd = measure_contents_breakdown(snapshots[-1]) if snapshots else {}
            source = (
                f"synthetic ({len(snapshots)} snapshots, final_msgs={len(snapshots[-1]) if snapshots else 0}, "
                f"raw_chars={final_bd.get('total_chars', 0):,}, sig_chars={final_bd.get('thought_signature_chars', 0):,})"
            )
        print(f"Shadow Replay Source: {source}")
        variants = run_compact_compare(snapshots)
        all_violations: list[str] = []
        for res in variants:
            all_violations.extend(res["violations"])
            print(f"\n[{res['label']}] reqs={res['requests']} compactions={res['compactions']} cliffs={res['cache_cliffs']} violations={len(res['violations'])}")
            print(f"  Wire chars   : {res['wire_raw_chars']:,} -> {res['wire_out_chars']:,} | sig_out={res['sig_out_chars']:,} ({res['sig_out_share_pct']}% of out wire)")
            print(f"  Tokens (LCP) : P={res['prompt_tokens']:,} C={res['cached_tokens']:,} ({res['cache_hit_pct']}%) U={res['uncached_tokens']:,}")
            print(f"  Eff cost     : d=0.10 -> {res['eff_d10']:,} | d=0.25 -> {res['eff_d25']:,} | p95={res['p95_ms']}ms")
        if all_violations:
            for item in all_violations[:10]:
                print(f"  VIOLATION: {item}")
            return 2
        return 0

    if args.transcript is None:
        parser.error("transcript path is required unless --mode compact-compare is used")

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
