"""Live benchmark v2 (round 9): fair arms, reliable judging, resumable.

Arms (same evidence pack, same output contract, prompt-char budget capped):
  A single    : one thinking/high call
  C single+vf : thinking/high plan -> fast verification/revision call
  B qm        : blind read -> plan -> adversarial challenge -> SYNTHESIS
                (only the synthesis is judged, never plan+challenge glued)

Judging: two independent fast/low judges, output order rotated between
them, decision rubric, strict JSON. A failed judge is "invalid", never a
tie. Full arm outputs are stored in the record so judging can be repeated
with --judge-only without re-running the expensive arms. Per-call
checkpoints in <out>.state.json make resume skip finished calls.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from frostbyte import debate_engine, debate_providers, smart_router, state_store  # noqa: E402

REPO = Path(__file__).resolve().parents[1]

TASKS = [
    {"id": "t01", "goal": "Instrument per-call prompt_bytes_sent for debate provider calls and expose it in cost-report."},
    {"id": "t02", "goal": "Dedupe debate_shared_slices per file (keep latest range) to shrink debate prompts."},
    {"id": "t03", "goal": "Merge mid_task_check reviewer call with post_fix_review so one call yields two verdicts."},
    {"id": "t04", "goal": "Replace the STEP1/STEP2 gate boilerplate after the first call with a 3-line summary."},
    {"id": "t05", "goal": "Make `frostbyte accept` mandatory in hook: block git commit until accepted_at exists."},
    {"id": "t06", "goal": "Add a failure ledger per session recording repeated gap classes and inject it as a checklist."},
    {"id": "t07", "goal": "Enforce helper as retrieval-only in lean mode too (no sign-off, objections still block)."},
    {"id": "t08", "goal": "Trigger mid_task_check only when the diff changes (drop the periodic path)."},
    {"id": "t09", "goal": "Cap total context_slices chars per session and evict oldest by file recency."},
    {"id": "t10", "goal": "Add live mode to `frostbyte bench` that runs tasks through the debate and scores them."},
]

CONTRACT = (
    "Reply with exactly these sections, <=350 words total (standalone; no meta-language "
    "about hypotheses, independent reads, rejected files, or Evidence headers):\n"
    "ROOT CAUSE: ...\n"
    "EVIDENCE: `path:line` (never `Symbol@L`) + symbol/behavior discriminating hypotheses\n"
    "DECISION: concrete minimal change (exact function, constant, lock, or snippet)\n"
    "RISKS: concurrency, backward-compatibility, or edge-case failures\n"
    "VERIFY: one targeted `pytest <test_file> -k <pattern>` command (never bare pytest) + expected\n"
)

RUBRIC = ("root_cause", "evidence", "decision", "risk", "verify")


# Arms/judges always run on the native Antigravity flash backend (round 10);
# only B synthesis+challenge may escalate via --synth-backend bridge|api.
SYNTH_BACKEND = "native"  # round 14: bridge = synthesis+challenge via Gemini web bridge


def call(prompt, *, model=None, effort=None, timeout=150, retries=1):
    """One native model call. Returns (text, prompt_chars, ok).

    model/effort are arm tier labels kept for the record; every arm/judge
    runs on the same native flash model, so arms differ only in method.
    """
    last = ""
    for _attempt in range(max(1, retries)):
        err = {}
        try:
            res = smart_router.call_helper_llm_json(
                prompt, mitm_dir=state_store.resolve_mitm_dir(),
                timeout_sec=debate_providers.debate_flash_timeout_sec(),
                helper_model=debate_providers.debate_flash_model(),
                max_tokens=debate_providers.debate_flash_max_tokens(),
                thinking_level=debate_providers.debate_flash_thinking_level(),
                raw_text=True, error_out=err)
            txt = str((res or {}).get("text") or "").strip()
            if txt:
                return txt, len(prompt), True
            last = f"native_empty:{err.get('error') or 'unknown'}"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(2)
    return f"(error) {last}", len(prompt), False


def call_escalated(prompt, kind="synthesis"):
    """Synthesis/challenge call honoring SYNTH_BACKEND.

    Bridge failures fall back to native flash; meta records transport,
    model, latency and fallback so the artifact shows what actually ran.
    Returns (text, prompt_chars, ok, meta).
    """
    if SYNTH_BACKEND not in ("bridge", "api"):
        text, chars, ok = call(prompt, model="pro", effort="medium")
        return text, chars, ok, {"transport": "native_flash", "fallback": False}
    if SYNTH_BACKEND == "api":
        text, meta = debate_providers.api_chat(prompt, kind=kind)
        if meta.get("ok"):
            return text, len(prompt), True, {"transport": "api", "fallback": False,
                                             "model": meta.get("model"),
                                             "latency_ms": meta.get("latency_ms"),
                                             "attempts": meta.get("attempts"),
                                             "usage": meta.get("usage") or {}}
        text, chars, ok = call(prompt, model="pro", effort="medium")
        return text, chars, ok, {"transport": "native_flash", "fallback": True,
                                 "api_error": meta.get("error"),
                                 "api_latency_ms": meta.get("latency_ms"),
                                 "attempts": meta.get("attempts")}
    text, meta = debate_providers.bridge_chat(prompt)
    if meta.get("ok"):
        return text, len(prompt), True, {"transport": "bridge", "fallback": False,
                                         "model": meta.get("model"),
                                         "latency_ms": meta.get("latency_ms")}
    text, chars, ok = call(prompt, model="pro", effort="medium")
    return text, chars, ok, {"transport": "native_flash", "fallback": True,
                             "bridge_error": meta.get("error"),
                             "bridge_latency_ms": meta.get("latency_ms")}


# ---------------------------------------------------------------- evidence
def build_evidence(goal, *, max_chars=16000, repo=REPO):
    """Deterministic shared evidence: goal-aware repo map + keyword slices."""
    keywords = debate_engine._goal_keywords(goal)
    repo_map = debate_engine.build_repo_map(repo, goal_keywords=keywords)
    parts = [f"Repo map:\n{repo_map}"]
    used = len(parts[0])
    if keywords:
        pat = re.compile("|".join(re.escape(k) for k in keywords if len(k) > 3), re.I)
        scored = []
        for path in sorted((repo / "src").rglob("*.py")):
            try:
                lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            hits = [i for i, ln in enumerate(lines) if pat.search(ln)]
            if hits:
                scored.append((len(hits), path, lines, hits))
        scored.sort(key=lambda t: -t[0])
        for _, path, lines, hits in scored[:6]:
            rel = path.relative_to(repo)
            seen = set()
            for i in hits[:4]:
                lo, hi = max(0, i - 3), min(len(lines), i + 4)
                if lo in seen:
                    continue
                seen.add(lo)
                chunk = f"\n--- {rel}:{lo + 1} ---\n" + "\n".join(lines[lo:hi])
                if used + len(chunk) > max_chars:
                    return "\n".join(parts)[:max_chars]
                parts.append(chunk)
                used += len(chunk)
    return "\n".join(parts)[:max_chars]


# ---------------------------------------------------------------- prompts
def single_prompt(goal, evidence):
    return ("You are a senior engineer working alone. Produce the best decision you can.\n"
            + CONTRACT + f"\nGoal: {goal}\n\nEvidence:\n{evidence}\n")


def verify_prompt(goal, evidence, plan):
    return ("You are a verifier. Check this plan against the evidence: wrong file:line, "
            "unstated assumptions, missing risks, unrunnable verification. Then output the "
            "CORRECTED final decision only (not a critique).\n" + CONTRACT +
            f"\nGoal: {goal}\n\nPlan:\n{plan[:3000]}\n\nEvidence:\n{evidence[:4000]}\n")


def blind_prompt(goal, evidence):
    # Slim blind (round 11): repo map capped, shorter output. Blind only needs
    # hypotheses + falsifiers; raw slices are paid once, in B-plan.
    return ("INDEPENDENT first read; no plan exists yet. In <=150 words: 3 most likely root "
            "causes/failure modes, evidence that confirms or falsifies each, smallest change. "
            "Cite file paths only; never invent file:line you have not seen.\n"
            f"\nGoal: {goal}\n\nEvidence:\n{evidence[:1200]}\n")


def plan_prompt(goal, evidence, blind=""):
    # Round 15: de-anchored B-plan. When blind is omitted (default in run_arms),
    # B-plan reasons purely from Evidence with zero anchoring bias, and blind is
    # reserved for post-plan disagreement checking. Keep optional blind block for
    # backwards-compatible callers/tests.
    if blind:
        return ("You are the architect. Form root cause from Evidence first. Notes below are "
                "UNVERIFIED hypotheses: adopt only if confirmed by Evidence; reject any file "
                "absent from Evidence.\n"
                + CONTRACT + f"\nGoal: {goal}\n\nNotes:\n{blind[:600]}\n\nEvidence:\n{evidence}\n")
    return ("You are the architect. Form root cause strictly from Evidence.\n"
            + CONTRACT + f"\nGoal: {goal}\n\nEvidence:\n{evidence}\n")


def challenge_prompt(goal, plan, evidence=""):
    # Slim challenge (round 11): key claims only, shorter output, and objections
    # must respect the goal's explicit constraints instead of expanding scope.
    return ("You are the adversary. In <=100 words: 2 strongest concrete objections "
            "(what breaks, unstated assumption) and the verification exposing each. "
            "Respect the goal's explicit constraints; do not propose keeping what the "
            "goal says to drop, or adding scope the goal does not ask for. FIRST "
            "fact-check citations: flag any file:line not in the valid anchors list.\n"
            f"\nGoal: {goal}\nValid anchors: {', '.join(debate_engine.evidence_citations(evidence))}\n"
            f"\nPlan:\n{plan[:1200]}\n")


def _repo_map_only(evidence):
    """Mirror debate_engine._build_blind_prompt: blind read sees goal + repo map, not raw slices."""
    if evidence.lstrip().startswith("--- "):
        return ""
    return evidence.split("\n--- ", 1)[0]


def relevant_evidence(evidence, *texts, max_chars=1200):
    """Select compact evidence chunks matching file paths cited in texts."""
    if not evidence or max_chars <= 0:
        return ""
    if "\n--- " not in evidence and not evidence.lstrip().startswith("--- "):
        return evidence[:max_chars]
    parts = re.split(r"(?=^--- |\n--- )", evidence)
    chunks = [p.lstrip("\n") for p in parts if p.lstrip().startswith("--- ")]
    if not chunks:
        return evidence[:max_chars]
    blob = "\n".join(t for t in texts if t)
    cited = {m.group(0).replace("\\", "/").lower()
             for m in re.finditer(r"[\w./\\-]+\.py\b", blob)}
    cited_names = {c.rsplit("/", 1)[-1] for c in cited}
    matched, fallback = [], []
    for ch in chunks:
        header = ch.splitlines()[0].replace("\\", "/").lower()
        if any(c in header for c in cited) or any(n in header for n in cited_names):
            matched.append(ch)
        else:
            fallback.append(ch)
    out, used = [], 0
    for ch in matched + fallback:
        sep = "\n\n" if out else ""
        if used + len(sep) + len(ch) > max_chars:
            if not out:
                return ch[:max_chars]
            break
        out.append(ch)
        used += len(sep) + len(ch)
    return "\n\n".join(out)[:max_chars]


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "off", "no")


def _synth_ev_chars() -> int:
    raw = os.environ.get("FROSTBYTE_BENCH_SYNTH_EV_CHARS")
    if raw is None or not raw.strip():
        return 2400
    try:
        return max(400, min(6000, int(raw.strip())))
    except ValueError:
        return 2400


def synthesis_prompt(goal, evidence, plan, challenge, anchors=""):
    # Round 16: grounded verifier-editor with full plan (<=2500 chars covers
    # the 350-word CONTRACT) and compact cited code slices (no repo_map bloat).
    ev_block = f"\n\nEvidence:\n{evidence}" if evidence else ""
    return ("You are the synthesizer. Verify Plan and Review against Evidence: keep what "
            "holds, fix any wrong root cause, file, or citation disproved by Evidence or "
            "Review, and output ONE final decision only. "
            "Citation rule: keep valid `path:line`; NEVER invent a line number.\n"
            + CONTRACT +
            f"\nGoal: {goal}\n\nPlan:\n{plan[:2500]}\n\nReview:\n{challenge[:600]}{ev_block}\n")


def judge_prompt(goal, outputs, ground_truth=""):
    """outputs: list of (label, text) already rotated/anonymized by caller."""
    body = "\n\n".join(f"--- Output {i + 1} ---\n{t[:3500]}" for i, (_, t) in enumerate(outputs))
    truth = f"\nSealed ground truth (judge only): {ground_truth}\n" if ground_truth else ""
    keys = ",".join(f'"{k}":n' for k in RUBRIC)
    return (
        "You are a blind judge. Engineers answered the same goal; identities hidden. "
        "Score each output 1-5 per rubric key: root_cause correctness, evidence quality "
        "(discriminating file:line), decision quality, risk coverage, verification that "
        "could prove it wrong. Penalize verbosity with no decision value. "
        "Reply ONLY JSON:\n"
        '{"scores":{"1":{' + keys + '},"2":{...},"3":{...}},"winner":"1|2|3|tie","why":"<=40 words"}\n'
        f"\nGoal: {goal}\n{truth}\n{body}\n")


def parse_judge(raw, n_outputs=3):
    """Strict parse; returns dict or None (invalid, never silently a tie)."""
    if not raw or "{" not in raw:
        return None
    try:
        jd = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
        scores = jd["scores"]
        for i in range(1, n_outputs + 1):
            s = scores[str(i)]
            for k in RUBRIC:
                v = int(s[k])
                if not 1 <= v <= 5:
                    return None
        if str(jd.get("winner")) not in {str(i) for i in range(1, n_outputs + 1)} | {"tie"}:
            return None
        return {"scores": scores, "winner": str(jd["winner"]), "why": str(jd.get("why") or "")[:300]}
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- state
class State:
    """Per-call checkpoint so resume never re-pays a finished call."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = {}
        if self.path.is_file():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                self.data = {}

    def get(self, key):
        return self.data.get(key)

    def put(self, key, value):
        self.data[key] = value
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)


def cached_call(state, key, prompt, **kw):
    hit = state.get(key)
    if hit and hit.get("ok"):
        return hit["text"], hit["chars"], True
    text, chars, ok = call(prompt, **kw)
    state.put(key, {"text": text, "chars": chars, "ok": ok})
    return text, chars, ok


def blind_plan_disagreement(blind, plan, evidence=""):
    """Round 12: shared sharp trigger from debate_engine (root-cause
    substance, ignored blind hypotheses, missing line citations, scope
    expansion). Returns {"triggered", "reasons", "signals"}; the round-11
    file-overlap trigger never fired because the plan sees the blind read."""
    return debate_engine.blind_plan_disagreement(blind, plan, evidence=evidence)


# ---------------------------------------------------------------- arms
def run_arms(task, evidence, state, budget_chars):
    goal, tid = task["goal"], task["id"]
    arms, calls = {}, []

    def step(name, prompt, model, effort):
        text, chars, ok = cached_call(state, f"{tid}:{name}", prompt,
                                      model=model, effort=effort)
        calls.append({"step": name, "model": model, "effort": effort,
                      "prompt_chars": chars, "ok": ok})
        return text, ok

    def step_escalated(name, prompt):
        hit = state.get(f"{tid}:{name}")
        if hit and hit.get("ok"):
            text, chars, ok, meta = hit["text"], hit["chars"], True, hit.get("meta") or {}
        else:
            kind = "challenge" if "challenge" in name else "synthesis"
            text, chars, ok, meta = call_escalated(prompt, kind=kind)
            state.put(f"{tid}:{name}", {"text": text, "chars": chars, "ok": ok, "meta": meta})
        calls.append({"step": name, "model": meta.get("model") or SYNTH_BACKEND,
                      "effort": "-", "prompt_chars": chars, "ok": ok, **meta})
        return text, ok

    ev = evidence[:budget_chars]
    a, ok_a = step("A", single_prompt(goal, ev), "pro", "medium")
    arms["A"] = {"text": a, "ok": ok_a}

    # C reuses A's identical single call: paying twice for the same
    # prompt+model would be exactly the waste this benchmark measures.
    c, ok2 = step("C", verify_prompt(goal, ev, a), "fast", "low")
    arms["C"] = {"text": c, "ok": ok_a and ok2}

    # D = production architecture C default (debate_engine builders):
    # plan purely from evidence, then evidence-backed verifier with the
    # shared CONTRACT. Judged against A and legacy C for equivalence.
    d_plan, okd1 = step("D-plan", debate_engine.build_plan_prompt(goal, ev), "pro", "medium")
    d_plan, d_plan_gate = debate_engine.repair_citations(d_plan, ev, REPO)
    d, okd2 = step("D", debate_engine.build_verifier_prompt(goal, ev, d_plan), "fast", "low")
    d, d_gate = debate_engine.repair_citations(d, ev, REPO)
    arms["D"] = {"text": d, "ok": okd1 and okd2,
                 "intermediates": {"plan": d_plan,
                                   "citation_gate": {"plan": d_plan_gate, "final": d_gate}}}

    # Round 16: de-anchored B-plan -> evidence-based B-synth verifier.
    # Noisy adversarial B-challenge is off by default (FROSTBYTE_BENCH_CHALLENGE=1
    # to opt in); B-blind follows challenge unless FROSTBYTE_BENCH_BLIND overrides,
    # keeping total B prompt cost <= 2.0x A while B-synth verifies full plan + slices.
    use_challenge = _env_flag("FROSTBYTE_BENCH_CHALLENGE", False)
    use_blind = _env_flag("FROSTBYTE_BENCH_BLIND", use_challenge)
    if use_blind:
        blind, ok1 = step("B-blind", blind_prompt(goal, _repo_map_only(ev)), "pro", "medium")
    else:
        blind, ok1 = "", True
        calls.append({"step": "B-blind-skipped", "model": "-", "effort": "-",
                      "prompt_chars": 0, "ok": True})
    plan, ok2 = step("B-plan", plan_prompt(goal, ev), "pro", "medium")
    plan, plan_gate = debate_engine.repair_citations(plan, ev, REPO)
    if use_challenge and blind:
        trigger = blind_plan_disagreement(blind, plan, ev)
        disagreement = bool(trigger["triggered"])
    else:
        trigger = {"triggered": False, "reasons": ["challenge_disabled"], "signals": {}}
        disagreement = False
    if disagreement:
        chal, ok3 = step_escalated("B-challenge", challenge_prompt(goal, plan, ev))
    else:
        chal, ok3 = ("Check this plan against the Evidence: wrong file:line, unstated "
                     "assumptions, missing risks, unrunnable verification. Do not attack "
                     "sound decisions generally or add scope.", True)
        calls.append({"step": "B-challenge-skipped", "model": "-", "effort": "-",
                      "prompt_chars": 0, "ok": True})
    anchors = ", ".join(debate_engine.evidence_citations(ev))
    synth_ev = relevant_evidence(ev, plan, chal, blind, max_chars=_synth_ev_chars())
    synth, ok4 = step_escalated("B", synthesis_prompt(goal, synth_ev, plan, chal, anchors))
    synth, synth_gate = debate_engine.repair_citations(synth, ev, REPO)
    arms["B"] = {"text": synth, "ok": all([ok1, ok2, ok3, ok4]),
                 "intermediates": {"blind": blind, "plan": plan, "challenge": chal,
                                   "disagreement": disagreement,
                                   "disagreement_trigger": trigger,
                                   "citation_gate": {"plan": plan_gate, "synthesis": synth_gate}}}
    return arms, calls


def judge_task(task, arms, state):
    """Two fast judges, rotated order. Returns judgments + validity."""
    labels = [k for k in ("A", "B", "C", "D") if arms.get(k, {}).get("ok")]
    if len(labels) < 2:
        return {"valid": False, "reason": "arm_failure", "judgments": [], "winner": "invalid"}
    seed = int(hashlib.sha1(task["id"].encode()).hexdigest(), 16)
    judgments = []
    for j in range(2):
        order = labels[seed % len(labels):] + labels[:seed % len(labels)]
        if j == 1:
            order = list(reversed(order))
        outputs = [(k, arms[k]["text"]) for k in order]
        prompt = judge_prompt(task["goal"], outputs, task.get("ground_truth", ""))
        raw, chars, ok = cached_call(state, f"{task['id']}:judge{j}", prompt,
                                     model="fast", effort="low",
                                     timeout=60, retries=3)
        parsed = parse_judge(raw, len(outputs)) if ok else None
        if parsed is None:
            judgments.append({"judge": j, "valid": False, "raw": raw[:500],
                              "prompt_chars": chars})
            continue
        by_arm = {order[i]: parsed["scores"][str(i + 1)] for i in range(len(order))}
        winner = "tie" if parsed["winner"] == "tie" else order[int(parsed["winner"]) - 1]
        judgments.append({"judge": j, "valid": True, "order": order, "scores": by_arm,
                          "winner": winner, "why": parsed["why"], "prompt_chars": chars})
    valid = [x for x in judgments if x["valid"]]
    return {"valid": bool(valid), "judgments": judgments,
            "winner": valid[0]["winner"] if valid and all(
                x["winner"] == valid[0]["winner"] for x in valid) else
            ("disagreement" if valid else "invalid")}


def summarize(records):
    valid = [r for r in records if r["judging"]["valid"]]
    wins = {}
    for r in valid:
        w = r["judging"]["winner"]
        wins[w] = wins.get(w, 0) + 1
    return {"tasks": len(records), "valid": len(valid),
            "valid_rate": round(len(valid) / len(records), 3) if records else 0,
            "wins": wins,
            "total_prompt_chars": sum(c["prompt_chars"] for r in records for c in r["calls"])}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--tasks", help="JSON file [{id,goal,ground_truth?}]; default built-in")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--budget-chars", type=int, default=5000,
                    help="evidence char cap shared by all arms")
    ap.add_argument("--judge-only", action="store_true",
                    help="re-judge stored arm outputs from --out records")
    ap.add_argument("--synth-backend", choices=("native", "bridge", "api"), default="native",
                    help="bridge = B synthesis+challenge via Gemini web bridge (round 14)")
    args = ap.parse_args()
    global SYNTH_BACKEND
    SYNTH_BACKEND = args.synth_backend

    out = Path(args.out)
    state = State(str(out) + ".state.json")
    tasks = json.loads(Path(args.tasks).read_text(encoding="utf-8")) if args.tasks else TASKS
    tasks = tasks[args.start: args.start + args.limit]

    existing = {}
    if out.is_file():
        for ln in out.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(ln)
                existing[rec["id"]] = rec
            except Exception:  # noqa: BLE001
                pass

    records = []
    for task in tasks:
        if not args.judge_only and task["id"] in existing:
            print(f"{task['id']}: already recorded, skipped", flush=True)
            records.append(existing[task["id"]])
            continue
        t0 = time.time()
        if args.judge_only:
            rec = existing.get(task["id"])
            if not rec or "arms" not in rec:
                print(f"{task['id']}: no stored arms, skipped", flush=True)
                continue
            arms, calls = rec["arms"], rec.get("calls", [])
        else:
            evidence = build_evidence(task["goal"], max_chars=args.budget_chars)
            arms, calls = run_arms(task, evidence, state, args.budget_chars)
        judging = judge_task(task, arms, state)
        rec = {"id": task["id"], "goal": task["goal"], "arms": arms, "calls": calls,
               "judging": judging, "secs": round(time.time() - t0, 1)}
        records.append(rec)
        print(json.dumps({"id": task["id"], "winner": judging["winner"],
                          "valid": judging["valid"]}), flush=True)

    mode = "w"
    with out.open(mode, encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    summary = summarize(records)
    print("SUMMARY " + json.dumps(summary), flush=True)
    if records and summary["valid_rate"] < 0.8:
        print("measurement failed: valid_rate < 0.8; do not use as a verdict", flush=True)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
