"""Live QM-vs-single-strong-model benchmark (blind scored), resumable.

QM-sim arm uses the relay only (the harness cannot drive the Main IDE):
  blind read (thinking/high) -> plan (thinking/high) -> adversarial challenge (pro)
Baseline arm: one thinking/high call with the same goal + repo map.
Judge: pro/medium, outputs anonymized and order-randomized per task.
"""

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from frostbyte import debate_engine, web_relay_client  # noqa: E402

REPO = str(Path(__file__).resolve().parents[1])

TASKS = [
    {"id": "t01", "goal": "Instrument per-call prompt_bytes_sent for relay tasks and expose it in cost-report."},
    {"id": "t02", "goal": "Dedupe debate_shared_slices per file (keep latest range) to shrink relay prompts."},
    {"id": "t03", "goal": "Merge mid_task_check relay call with post_fix_review so one call yields two verdicts."},
    {"id": "t04", "goal": "Replace the STEP1/STEP2 gate boilerplate after the first call with a 3-line summary."},
    {"id": "t05", "goal": "Make `frostbyte accept` mandatory in hook: block git commit until accepted_at exists."},
    {"id": "t06", "goal": "Add a failure ledger per session recording repeated gap classes and inject it as a checklist."},
    {"id": "t07", "goal": "Enforce helper as retrieval-only in lean mode too (no sign-off, objections still block)."},
    {"id": "t08", "goal": "Trigger relay mid_task_check only when the diff changes (drop the periodic path)."},
    {"id": "t09", "goal": "Cap total context_slices chars per session and evict oldest by file recency."},
    {"id": "t10", "goal": "Add live mode to `frostbyte bench` that runs tasks through the debate and scores them."},
]


def call(prompt: str, *, model: str, effort: str, relay: str, timeout: int = 75, retries: int = 2) -> tuple[str, int]:
    last = ""
    for attempt in range(retries):
        try:
            res = web_relay_client.stream_gemini_turn(
                prompt=prompt, relay_id=relay, model=model, effort=effort, timeout=timeout + attempt * 20
            )
            if isinstance(res, dict):
                if res.get("ok") is False:
                    last = f"not_ok:{res.get('status')}:{str(res.get('stderr') or '')[:120]}"
                    time.sleep(2)
                    continue
                txt = str((res.get("summary") or {}).get("text") or res.get("text") or res.get("display_text") or "")
                if not txt:
                    txt = json.dumps(res)[:4000]
                return txt.strip(), len(prompt)
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
            time.sleep(2)
    return f"(error) {last}", len(prompt)


def baseline_prompt(goal: str, repo_map: str) -> str:
    return (
        "You are a senior engineer working alone. Produce the best plan you can.\n"
        "Reply in <=250 words: root-cause hypotheses, the minimal change (file-level), the risks you "
        "would guard against, and how you would verify it.\n\n"
        f"Goal: {goal}\n\nRepo map:\n{repo_map}\n"
    )


def qm_blind_prompt(goal: str, repo_map: str) -> str:
    return (
        "You are doing an INDEPENDENT first read. No other engineer has proposed anything.\n"
        "In <=250 words: the 5 most likely failure modes or root causes, what evidence would confirm "
        "or falsify each, and the smallest change you would make.\n\n"
        f"Goal: {goal}\n\nRepo map:\n{repo_map}\n"
    )


def qm_plan_prompt(goal: str, repo_map: str, blind: str) -> str:
    return (
        "You are the architect. An independent first read is quoted below (not a plan).\n"
        "In <=300 words write the plan: root cause, minimal change (file:line where possible), risks, "
        "and a runnable verification command.\n\n"
        f"Goal: {goal}\n\nIndependent read:\n{blind[:2500]}\n\nRepo map:\n{repo_map}\n"
    )


def qm_challenge_prompt(goal: str, plan: str) -> str:
    return (
        "You are the adversary. In <=150 words give the 3 strongest concrete objections to this plan "
        "(what breaks, which assumption is unstated) and the verification that would expose each.\n\n"
        f"Goal: {goal}\n\nPlan:\n{plan[:2500]}\n"
    )


def judge_prompt(goal: str, out1: str, out2: str) -> str:
    return (
        "You are a blind judge. Two engineers answered the same goal; identities are hidden.\n"
        "Score each 1-5 on correctness, specificity/actionability, and risk+counterargument coverage.\n"
        "Penalize verbosity that adds no decision value. Reply ONLY JSON:\n"
        '{"scores":{"1":{"correctness":n,"specificity":n,"risk":n},"2":{...}},'
        '"winner":"1|2|tie","why":"<=60 words"}\n\n'
        f"Goal: {goal}\n\n--- Output 1 ---\n{out1[:3500]}\n\n--- Output 2 ---\n{out2[:3500]}\n"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--start", type=int, default=0)
    args = ap.parse_args()
    out = Path(args.out)
    done = set()
    if out.is_file():
        for ln in out.read_text(encoding="utf-8").splitlines():
            try:
                done.add(json.loads(ln)["id"])
            except Exception:
                pass
    repo_map = debate_engine.build_repo_map(Path(REPO), goal_keywords=[])
    results = []
    for idx, task in enumerate(TASKS):
        if idx < args.start or task["id"] in done or idx >= args.start + args.limit:
            continue
        t0 = time.time()
        relay = f"bench-{task['id']}"
        base, b_chars = call(baseline_prompt(task["goal"], repo_map), model="thinking", effort="high", relay="bench-base")
        blind, bl_chars = call(qm_blind_prompt(task["goal"], repo_map), model="thinking", effort="high", relay="bench-qm")
        plan, p_chars = call(qm_plan_prompt(task["goal"], repo_map, blind), model="thinking", effort="high", relay="bench-qm")
        chal, c_chars = call(qm_challenge_prompt(task["goal"], plan), model="pro", effort="medium", relay="bench-qm")
        qm_out = plan + "\n\nADVERSARIAL REVIEW:\n" + chal
        flip = int(hashlib.sha1(task["id"].encode()).hexdigest(), 16) % 2
        o1, o2 = (qm_out, base) if flip else (base, qm_out)
        jr, j_chars = call(judge_prompt(task["goal"], o1, o2), model="pro", effort="medium", relay="bench-judge")
        if "{" not in jr:
            jr2, _ = call(
                judge_prompt(task["goal"], o1, o2)
                + "\nSTRICT: reply with the JSON object and nothing else.",
                model="pro",
                effort="medium",
                relay="bench-judge",
            )
            if "{" in jr2:
                jr = jr2
        winner_raw = ""
        scores = {}
        try:
            start = jr.find("{")
            jd = json.loads(jr[start : jr.rfind("}") + 1]) if start >= 0 else {}
            winner_raw = str(jd.get("winner") or "")
            scores = jd.get("scores") or {}
            why = str(jd.get("why") or "")
        except Exception:
            why = jr[:300]
        qm_label = "1" if flip else "2"
        winner = "qm" if winner_raw == qm_label else ("baseline" if winner_raw in ("1", "2") else "tie")
        rec = {
            "id": task["id"],
            "goal": task["goal"],
            "winner": winner,
            "winner_raw": winner_raw,
            "scores": scores,
            "why": why,
            "judge_raw": jr[:800],
            "out_preview": {"1": o1[:200], "2": o2[:200]},
            "qcalls": 3,
            "chars": {"baseline": b_chars, "blind": bl_chars, "plan": p_chars, "challenge": c_chars, "judge": j_chars},
            "out_chars": {"baseline": len(base), "qm": len(qm_out)},
            "secs": round(time.time() - t0, 1),
        }
        results.append(rec)
        with out.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(json.dumps({k: rec[k] for k in ("id", "winner", "secs")}, ensure_ascii=False), flush=True)
    print(f"done {len(results)} tasks -> {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())