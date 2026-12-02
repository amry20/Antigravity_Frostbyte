"""Attribute prompt-cache misses in MITM usage.jsonl to concrete causes.

Usage: python tools/analyze_cache.py [--since ISO_TS] [--ttl 300]

For each main (non-helper) turn, compare with the previous main turn of the
same session (using ``session_key`` when recorded, or inferring session
boundaries per model for historical rows). "Unavoidable" uncached = new tokens
appended since previous turn (plus first turn of a session). "Excess" uncached
= uncached beyond that, i.e. prefix the server already saw in the same session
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


def _pick_session_prev(
    r: dict,
    model: str,
    active_sessions: dict[tuple[str, str], dict],
    seq_gen: list[int],
    ttl: int,
) -> tuple[tuple[str, str], dict | None]:
    """Resolve the session key and previous turn in the same session for row ``r``."""
    explicit_sk = r.get("session_key")
    if isinstance(explicit_sk, str) and explicit_sk:
        sk = (model, f"sk:{explicit_sk}")
        pv = active_sessions.get(sk)
        active_sessions[sk] = r
        return sk, pv

    r_msgs = int(r.get("messages") or 0)
    r_p = int(r.get("prompt_tokens") or 0)
    r_ts = _ts(r["ts"])
    r_sys = r.get("sys_hash")
    r_tools = r.get("tools_hash")
    r_tl = r.get("thinking_level_req")
    max_legacy_gap = max(ttl * 4, 3600)

    best_sk: tuple[str, str] | None = None
    best_pv: dict | None = None
    best_rank: tuple[int, int, int, int, int, float] | None = None

    for sk, cand in active_sessions.items():
        if sk[0] != model or sk[1].startswith("sk:"):
            continue
        c_msgs = int(cand.get("messages") or 0)
        c_p = int(cand.get("prompt_tokens") or 0)
        c_ts = _ts(cand["ts"])
        gap = r_ts - c_ts
        if gap < 0 or gap > max_legacy_gap:
            continue
        if r_msgs < c_msgs:
            continue
        if r_msgs <= 2 and c_msgs > 2:
            continue
        if r_msgs <= 2 and c_msgs <= 2 and int(r.get("cached_tokens") or 0) == 0:
            if (r_sys and r_sys != cand.get("sys_hash")) or (r_tools and r_tools != cand.get("tools_hash")) or gap > 60:
                continue

        same_ctx = 0 if (r_sys == cand.get("sys_hash") and r_tools == cand.get("tools_hash")) else 1
        delta_msgs = r_msgs - c_msgs
        same_tl = 0 if r_tl == cand.get("thinking_level_req") else 1
        rank = (same_ctx, delta_msgs // 6, same_tl, delta_msgs, abs(r_p - c_p), -c_ts)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_sk = sk
            best_pv = cand

    if best_sk is None:
        seq_gen[0] += 1
        best_sk = (model, f"legacy:{seq_gen[0]}")

    active_sessions[best_sk] = r
    # Bound active legacy sessions per model to avoid stale matches.
    model_legacy = [(k, _ts(v["ts"])) for k, v in active_sessions.items() if k[0] == model and not k[1].startswith("sk:")]
    if len(model_legacy) > 16:
        oldest_k = min(model_legacy, key=lambda item: item[1])[0]
        active_sessions.pop(oldest_k, None)
    return best_sk, best_pv


def analyze(usage: list[dict], ledger: list[dict], ttl: int) -> dict:
    # ledger rows are written at request time with the same ts + messages
    led = {(r.get("ts"), r.get("messages")): r for r in ledger}
    active_sessions: dict[tuple[str, str], dict] = {}
    seen_sessions: set[tuple[str, str]] = set()
    seq_gen = [0]
    causes = collections.Counter()
    cause_tok = collections.Counter()
    tot = collections.Counter()
    per_model = collections.defaultdict(collections.Counter)
    samples = collections.defaultdict(list)

    for r in usage:
        if r.get("is_helper") or r.get("status_code") != 200:
            continue
        mname = str(r.get("model") or "")
        # Legacy rows lack is_helper: drop single-message helper/status calls.
        if int(r.get("messages") or 0) <= 1 and ("flash-lite" in mname or "sonar" in mname):
            continue
        p, c = int(r.get("prompt_tokens") or 0), int(r.get("cached_tokens") or 0)
        if p <= 0:
            continue
        m = str(r.get("model") or "?")
        u = p - c
        tot["turns"] += 1
        tot["prompt"] += p
        tot["cached"] += c
        per_model[m]["prompt"] += p
        per_model[m]["cached"] += c
        per_model[m]["turns"] += 1
        lr = led.get((r.get("ts"), r.get("messages")), {})
        sk, pv = _pick_session_prev(r, m, active_sessions, seq_gen, ttl)
        seen_sessions.add(sk)
        if pv is None:
            cause, unavoid = "first_turn_of_session", u
        else:
            unavoid = max(0, p - int(pv.get("prompt_tokens") or 0))
            excess = max(0, u - unavoid)
            gap = _ts(r["ts"]) - _ts(pv["ts"])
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
            elif r.get("tools_hash") and r.get("tools_hash") != pv.get("tools_hash"):
                cause = "tools_changed"
            elif r.get("sys_hash") and r.get("sys_hash") != pv.get("sys_hash"):
                cause = "system_prompt_changed"
            elif r.get("thinking_level_req") != pv.get("thinking_level_req"):
                cause = "thinking_level_changed"
            elif r.get("context_config_hash") != pv.get("context_config_hash"):
                cause = "config_changed_legacy"
            elif lr_ev["tail"]:
                cause = "tail_rewrite"
            elif r.get("messages", 0) < pv.get("messages", 0):
                cause = "history_shrunk_ide_side"
            elif gap > ttl:
                cause = "ttl_gap"
            elif 0 <= unavoid < 2049 and 2040 <= (int(pv.get("prompt_tokens") or 0) - c) <= 2056:
                cause = "implicit_cache_block_window"
            else:
                cause = "unexplained"
        excess_tok = max(0, u - unavoid) if pv is not None else 0
        tot["unavoidable"] += min(u, unavoid) if pv is not None else u
        tot["excess"] += excess_tok
        causes[cause] += 1
        cause_tok[cause] += excess_tok
        if cause not in ("ok", "first_turn_of_session") and len(samples[cause]) < 4:
            samples[cause].append((r["ts"], m, r.get("messages"), p, c, excess_tok))
    tot["sessions"] = len(seen_sessions)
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
    print(f"main turns={t['turns']} sessions={t['sessions']} prompt={t['prompt']:,} cached={t['cached']:,} "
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
