"""Attribute prompt-cache misses in MITM usage.jsonl to concrete causes.

Usage: python tools/analyze_cache.py [--since ISO_TS] [--ttl 300]

For each main (non-helper) turn, compare with the previous main turn of the
same model. "Unavoidable" uncached = new tokens appended since previous turn.
"Excess" uncached = uncached beyond that, i.e. prefix the server already saw
but failed to reuse. Excess is attributed to the first matching cause.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
from datetime import datetime
from pathlib import Path


def _data_dir() -> Path:
    la = os.environ.get("LOCALAPPDATA")
    return (Path(la) / "frostbyte" if la else Path.home() / ".local/share/frostbyte") / "mitm"


def _load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def _ts(s: str) -> float:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").timestamp()


def analyze(usage: list[dict], ledger: list[dict], ttl: int) -> dict:
    # ledger rows are written at request time with the same ts + messages
    led = {(r.get("ts"), r.get("messages")): r for r in ledger}
    prev_by_key: dict[tuple[str, str], dict] = {}
    prev_by_cfg: dict[tuple[str, str, str], dict] = {}
    causes = collections.Counter()
    cause_tok = collections.Counter()
    tot = collections.Counter()
    per_model = collections.defaultdict(collections.Counter)
    samples = collections.defaultdict(list)

    for r in usage:
        if r.get("is_helper") or r.get("is_checkpoint") or r.get("status_code") != 200:
            continue
        mname = str(r.get("model") or "")
        # Legacy rows lack is_helper: drop single-message helper/status calls.
        if int(r.get("messages") or 0) <= 1 and ("flash-lite" in mname or "sonar" in mname):
            continue
        p, c = int(r.get("prompt_tokens") or 0), int(r.get("cached_tokens") or 0)
        if p <= 0:
            continue
        m = str(r.get("model") or "?")
        sid = str(r.get("session_id") or "")
        u = p - c
        tot["turns"] += 1
        tot["prompt"] += p
        tot["cached"] += c
        per_model[m]["prompt"] += p
        per_model[m]["cached"] += c
        per_model[m]["turns"] += 1
        lr = led.get((r.get("ts"), r.get("messages")), {})

        # Group by (model, session_id) when session_id is available; otherwise fall back to model.
        group_key = (m, sid)
        pv = prev_by_key.get(group_key)
        interleaved_pv = None
        if not sid and pv is not None:
            cfg_key = (m, str(r.get("tools_hash") or ""), str(r.get("sys_hash") or ""))
            if (r.get("tools_hash") != pv.get("tools_hash") or r.get("sys_hash") != pv.get("sys_hash")) and cfg_key in prev_by_cfg:
                interleaved_pv = prev_by_cfg[cfg_key]
            prev_by_cfg[cfg_key] = r
        elif not sid:
            cfg_key = (m, str(r.get("tools_hash") or ""), str(r.get("sys_hash") or ""))
            prev_by_cfg[cfg_key] = r
        prev_by_key[group_key] = r

        cmp_pv = interleaved_pv if interleaved_pv is not None else pv
        if cmp_pv is None:
            cause, unavoid = "first_turn_of_model", 0
        else:
            unavoid = max(0, p - int(cmp_pv.get("prompt_tokens") or 0))
            excess = max(0, u - unavoid)
            gap = _ts(r["ts"]) - _ts(cmp_pv["ts"])
            lr_ev = {
                "compact": r.get("compact_new_epoch", lr.get("compact_fresh") or lr.get("compact_extended")),
                "prefix": r.get("prefix_advanced", lr.get("fresh") or lr.get("extended")),
                "tail": r.get("tail_rewritten", lr.get("tail_rewritten")),
            }
            if excess < 0.05 * p:
                cause = "ok"
            elif lr_ev["compact"]:
                cause = "compact_epoch"
            elif lr_ev["prefix"]:
                cause = "prefix_boundary_advance"
            elif gap > ttl:
                cause = "ttl_gap"
            elif interleaved_pv is not None:
                cause = "interleaved_subagent_or_session"
            elif r.get("tools_hash") and r.get("tools_hash") != cmp_pv.get("tools_hash"):
                cause = "tools_changed"
            elif r.get("sys_hash") and r.get("sys_hash") != cmp_pv.get("sys_hash"):
                cause = "system_prompt_changed"
            elif r.get("thinking_level_req") != cmp_pv.get("thinking_level_req"):
                cause = "thinking_level_changed"
            elif r.get("context_config_hash") != cmp_pv.get("context_config_hash"):
                cause = "config_changed_legacy"
            elif 0 <= unavoid < 2049 and 0 < (int(cmp_pv.get("prompt_tokens") or 0) - c) <= 2056:
                cause = "implicit_cache_block_window"
            elif lr_ev["tail"]:
                cause = "tail_rewrite"
            elif r.get("messages", 0) < cmp_pv.get("messages", 0):
                cause = "history_shrunk_ide_side"
            else:
                cause = "unexplained"
        excess_tok = max(0, u - unavoid) if cmp_pv is not None else u
        tot["unavoidable"] += min(u, unavoid) if cmp_pv is not None else 0
        tot["excess"] += excess_tok
        causes[cause] += 1
        cause_tok[cause] += excess_tok
        if cause not in ("ok",) and len(samples[cause]) < 4:
            samples[cause].append((r["ts"], m, r.get("messages"), p, c, excess_tok))
    return {"tot": tot, "causes": causes, "cause_tok": cause_tok, "per_model": per_model, "samples": samples}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="")
    ap.add_argument("--ttl", type=int, default=300)
    a = ap.parse_args()
    d = _data_dir()
    usage = [r for r in _load(d / "usage.jsonl") if r.get("ts", "") >= a.since]
    res = analyze(usage, _load(d / "ledger.jsonl"), a.ttl)
    t = res["tot"]
    print(f"main turns={t['turns']} prompt={t['prompt']:,} cached={t['cached']:,} "
          f"hit={100 * t['cached'] / max(1, t['prompt']):.1f}%")
    print(f"uncached: unavoidable(new tokens)={t['unavoidable']:,} excess(re-sent prefix)={t['excess']:,}")
    print("\nEXCESS BY CAUSE (turns, tokens):")
    for k, v in res["cause_tok"].most_common():
        print(f"  {k:28s} {res['causes'][k]:4d}  {v:>10,}")
    print("\nPER MODEL:")
    for m, c in sorted(res["per_model"].items(), key=lambda x: -x[1]["prompt"]):
        print(f"  {m:28s} turns={c['turns']:4d} prompt={c['prompt']:>11,} hit={100 * c['cached'] / max(1, c['prompt']):.1f}%")
    print("\nSAMPLES (ts, model, msgs, prompt, cached, excess):")
    for k, s in res["samples"].items():
        for row in s:
            print(f"  {k:28s} {row}")


if __name__ == "__main__":
    main()
