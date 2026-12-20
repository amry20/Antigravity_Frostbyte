"""Offline tests for scripts/bench_quality_live.py (round 9 harness)."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "bench_quality_live", ROOT / "scripts" / "bench_quality_live.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)

GOOD = json.dumps({
    "scores": {str(i): {"root_cause": 4, "evidence": 3, "decision": 4,
                        "risk": 3, "verify": 5} for i in (1, 2, 3)},
    "winner": "2", "why": "best evidence"})


def test_parse_judge_strict():
    assert bench.parse_judge(GOOD)["winner"] == "2"
    assert bench.parse_judge("(error) timeout") is None
    assert bench.parse_judge('{"scores":{},"winner":"9"}') is None
    bad = json.loads(GOOD); bad["scores"]["1"]["risk"] = 9
    assert bench.parse_judge(json.dumps(bad)) is None


def test_synthesis_is_only_judged_qm_output():
    p = bench.synthesis_prompt("g", "ev", "PLAN", "CHALLENGE")
    assert "ONE final decision" in p and "PLAN" in p and "CHALLENGE" in p
    p_no_ev = bench.synthesis_prompt("g", "", "PLAN", "CHALLENGE")
    assert "\n\nEvidence:\n" not in p_no_ev


def test_arm_b_sends_raw_evidence_once(tmp_path, monkeypatch):
    seen = {}

    def fake_call(prompt, **kw):
        seen[prompt.splitlines()[0]] = prompt
        return "ok", len(prompt), True

    monkeypatch.setattr(bench, "call", fake_call)
    monkeypatch.setenv("FROSTBYTE_BENCH_CHALLENGE", "1")
    assert bench._repo_map_only("--- bench.py:1 ---\nx = 1\n") == ""
    ev = "Repo map:\nbench.py\n" + "\n--- bench.py:1 ---\n" + ("x = 1\n" * 1500)
    st = bench.State(tmp_path / "state.json")
    _, calls = bench.run_arms({"id": "t00", "goal": "g"}, ev, st, 16000)
    by_step = {c["step"]: c["prompt_chars"] for c in calls}
    assert by_step["B-blind"] < 500
    assert by_step["B-plan"] > len(ev)
    assert by_step["B"] < 3500  # round 16: full plan[:2500] + <=2400-char targeted Evidence slice
    blind_p = next(v for k, v in seen.items() if k.startswith("INDEPENDENT first read"))
    plan_p = next(v for k, v in seen.items() if k.startswith("You are the architect"))
    synth_p = next(v for k, v in seen.items() if k.startswith("You are the synthesizer"))
    assert "x = 1" not in blind_p
    assert "x = 1" in plan_p
    assert "Notes:" not in plan_p  # round 15: de-anchored from blind read
    assert "Evidence:" in synth_p
    assert len(bench.relevant_evidence(ev, "bench.py", max_chars=2400)) <= 2400


def test_round16_default_skips_noisy_challenge_and_blind(tmp_path, monkeypatch):
    monkeypatch.delenv("FROSTBYTE_BENCH_CHALLENGE", raising=False)
    monkeypatch.delenv("FROSTBYTE_BENCH_BLIND", raising=False)
    monkeypatch.setattr(bench, "call", lambda prompt, **kw: ("ok", len(prompt), True))
    ev = "Repo map:\nbench.py\n\n--- bench.py:1 ---\nx = 1\n"
    _, calls = bench.run_arms({"id": "t01", "goal": "g"}, ev, bench.State(tmp_path / "s.json"), 16000)
    steps = [c["step"] for c in calls]
    assert "B-blind-skipped" in steps
    assert "B-challenge-skipped" in steps
    assert "B-blind" not in steps
    assert "B-challenge" not in steps


def test_verifier_challenger_prompt_toggle(monkeypatch):
    from frostbyte import debate_engine
    monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", "1")
    monkeypatch.delenv("FROSTBYTE_VERIFIER_CHALLENGER", raising=False)
    board = {
        "goal_summary": "test goal",
        "plan_author": "main",
        "blind_analysis": {"summary": "done"},
        "plan_debate_log": [{"round": 0, "role": "executor", "stance": "propose", "note": "plan"}],
    }
    p_ver = debate_engine._build_full_debate_prompt(board, "challenger")
    assert "Challenger VERIFIER (Quality Mode)" in p_ver
    assert "Do not attack sound decisions generally" in p_ver
    # Architecture C default: legacy adversary env alone cannot revive it.
    monkeypatch.setenv("FROSTBYTE_VERIFIER_CHALLENGER", "0")
    p_still_ver = debate_engine._build_full_debate_prompt(board, "challenger")
    assert "Challenger VERIFIER (Quality Mode)" in p_still_ver
    # Adversary only returns with explicit collaboration opt-in.
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")
    p_adv = debate_engine._build_full_debate_prompt(board, "challenger")
    assert "Challenger ARCHITECT + ADVERSARY (Quality Mode)" in p_adv


def test_judge_invalid_is_not_tie(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "call",
                        lambda *a, **k: ("(error) curl 28", 10, False))
    arms = {k: {"text": "x", "ok": True} for k in "ABC"}
    out = bench.judge_task({"id": "tX", "goal": "g"}, arms,
                           bench.State(tmp_path / "s.json"))
    assert out["valid"] is False and out["winner"] == "invalid"


def test_two_judges_rotated_and_mapped(tmp_path, monkeypatch):
    seen_orders = []
    def fake(prompt, **kw):
        seen_orders.append(prompt)
        return GOOD, len(prompt), True
    monkeypatch.setattr(bench, "call", fake)
    arms = {k: {"text": f"output-{k}", "ok": True} for k in "ABC"}
    out = bench.judge_task({"id": "t01", "goal": "g"}, arms,
                           bench.State(tmp_path / "s.json"))
    assert out["valid"] is True
    js = out["judgments"]
    assert js[0]["order"] == list(reversed(js[1]["order"]))
    assert set(js[0]["scores"]) == {"A", "B", "C"}


def test_state_checkpoint_skips_finished_call(tmp_path, monkeypatch):
    calls = []
    def fake(prompt, **kw):
        calls.append(prompt)
        return "done", len(prompt), True
    monkeypatch.setattr(bench, "call", fake)
    st = bench.State(tmp_path / "s.json")
    bench.cached_call(st, "k", "p", model="fast", effort="low")
    bench.cached_call(st, "k", "p", model="fast", effort="low")
    assert len(calls) == 1


def test_evidence_shared_and_capped(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(
        "def dedupe_slices():\n    pass\n" * 50, encoding="utf-8")
    ev = bench.build_evidence("dedupe slices", max_chars=500, repo=tmp_path)
    assert len(ev) <= 500 and "Repo map" in ev


def test_summary_valid_rate():
    recs = [{"judging": {"valid": True, "winner": "B"}, "calls": []},
            {"judging": {"valid": False, "winner": "invalid"}, "calls": []}]
    s = bench.summarize(recs)
    assert s["valid_rate"] == 0.5 and s["wins"] == {"B": 1}


def test_destructive_guard_and_fresh_flag():
    import sys
    sys.path.insert(0, str(ROOT / "src"))
    from frostbyte.runner import destructive_command_reason as d
    import inspect
    from frostbyte import runner
    assert d("python -m pytest -q") == ""
    assert "refused" in d("rm -rf build")
    assert "refused" in d("Remove-Item x -Recurse -Force")
    assert "refused" in d("git clean -fd")
    assert "fresh" in inspect.signature(runner.run_wrapped_command).parameters


def test_round11_slim_prompts_and_citation_rule():
    ev = "Repo map:\n" + "x" * 5000
    assert len(bench.blind_prompt("g", ev)) < 1600
    assert "never invent file:line" in bench.blind_prompt("g", ev)
    assert len(bench.challenge_prompt("g", "p" * 5000)) < 2300
    synth = bench.synthesis_prompt("g", "ev-slice", "plan", "chal")
    assert "NEVER invent a line number" in synth
    assert "Verify Plan and Review against Evidence" in synth
    assert "Evidence:\nev-slice" in synth


def test_relevant_evidence_prioritizes_cited_files():
    ev = (
        "Repo map:\na.py\nb.py\n"
        "\n--- src/a.py:10 ---\nalpha = 1\n"
        "\n--- src/b.py:20 ---\nbeta = 2\n"
    )
    picked = bench.relevant_evidence(ev, "fix src/b.py:20", max_chars=40)
    assert "src/b.py:20" in picked and "beta = 2" in picked
    assert len(picked) <= 40


def test_round12_disagreement_trigger():
    # Convergent: same root-cause substance, line-cited evidence, no new scope.
    blind = ("1. Periodic timer in src/frostbyte/debate_engine.py triggers "
             "mid_task_check unconditionally without diff gating.\n"
             "2. State store src/frostbyte/collab_blackboard.py lacks diff hash "
             "tracking to skip unchanged diffs.")
    plan = ("ROOT CAUSE: periodic timer in debate_engine.py triggers "
            "mid_task_check unconditionally without diff gating; the state "
            "store lacks diff hash tracking to skip unchanged diffs.\n"
            "EVIDENCE: src/frostbyte/debate_engine.py:120, "
            "src/frostbyte/collab_blackboard.py:40\n"
            "DECISION: gate on diff hash in collab_blackboard.py.")
    trig = bench.blind_plan_disagreement(blind, plan)
    assert trig["triggered"] is False and trig["reasons"] == []
    # No line citations -> adversary must run even if files agree.
    no_lines = plan.replace("debate_engine.py:120", "debate_engine.py")
    no_lines = no_lines.replace("collab_blackboard.py:40", "collab_blackboard.py")
    trig = bench.blind_plan_disagreement(blind, no_lines)
    assert trig["triggered"] is True
    assert "plan_no_line_citations" in trig["reasons"]
    # Root-cause divergence: plan blames something the blind never raised.
    diverged = ("ROOT CAUSE: quota accounting double-counts weekly tokens in "
                "the ledger rollup.\nEVIDENCE: src/frostbyte/quota.py:9\n"
                "DECISION: fix ledger rollup.")
    trig = bench.blind_plan_disagreement(blind, diverged)
    assert trig["triggered"] is True
    assert "root_cause_divergence" in trig["reasons"]
    # Ignored blind hypothesis: second hypothesis vanishes from the plan.
    partial = ("ROOT CAUSE: periodic timer in debate_engine.py triggers "
               "mid_task_check unconditionally without diff gating.\n"
               "EVIDENCE: src/frostbyte/debate_engine.py:120\n"
               "DECISION: remove the timer.")
    trig = bench.blind_plan_disagreement(blind, partial)
    assert trig["triggered"] is True
    assert "blind_hypothesis_ignored" in trig["reasons"]
    # Empty either side always triggers; decision is recorded, never silent.
    assert bench.blind_plan_disagreement("", plan)["triggered"] is True
    assert bench.blind_plan_disagreement(blind, "")["triggered"] is True
    assert trig["signals"]["plan_line_citations"] == 1


def test_citation_gate_repairs_invented_citations():
    from frostbyte import debate_engine
    ev = "Repo map:\nx\n--- src/frostbyte/debate_engine.py:868 ---\ncode\n"
    assert debate_engine.evidence_citations(ev) == ["src/frostbyte/debate_engine.py:868"]
    rep = debate_engine.verify_citations(
        "debate_engine.py:868 fake_module.py:12 debate_engine.py@L99999", ev, ROOT)
    assert rep["valid"] == ["debate_engine.py:868"]
    assert set(rep["invalid"]) == {"fake_module.py:12", "debate_engine.py:99999"}
    fixed, _ = debate_engine.repair_citations(
        "see fake_module.py:12 and debate_engine.py@L99999 end", ev, ROOT)
    assert ":12" not in fixed and "99999" not in fixed


def test_plan_prompt_anti_anchoring_and_challenge_factcheck():
    p = bench.plan_prompt("g", "ev", "blind")
    assert "UNVERIFIED hypotheses" in p and "reject any file" in p
    ev = "--- src/frostbyte/debate_engine.py:868 ---\ncode\n"
    c = bench.challenge_prompt("g", "plan", ev)
    assert "fact-check citations" in c and "debate_engine.py:868" in c


def test_round14_qm_helper_guard(monkeypatch):
    from frostbyte import debate_engine
    monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", "1")
    monkeypatch.setenv("FROSTBYTE_QM_HELPER_RETRIEVAL_ONLY", "1")
    board = {
        "goal_summary": "test goal",
        "debate_repo_map": "m.py: sym\n" * 400,
        "blind_analysis": {"summary": "blind done"},
        "plan_debate_log": [
            {"actor": "challenger", "role": "reviewer", "stance": "propose", "note": "plan"},
            {"actor": "challenger", "role": "reviewer", "stance": "accept", "note": "ok"},
            {"actor": "main", "role": "executor", "stance": "accept", "note": "ok"},
        ],
        "helper_plan_vote": "pending",
        "reviewer_plan_vote": "agree",
        "debate_actor_stance": {"main": "accept", "challenger": "accept", "helper": "verify"},
    }
    assert debate_engine._select_next_actor_raw(board, available_actors={"helper", "challenger", "main"}) == "main"
    monkeypatch.setenv("FROSTBYTE_QM_HELPER_RETRIEVAL_ONLY", "0")
    assert debate_engine._select_next_actor_raw(board, available_actors={"helper", "challenger", "main"}) == "helper"


def test_debate_prompt_boilerplate_compact_per_role():
    from frostbyte import debate_engine

    repo_map = "m" * 3825
    board = {
        "goal_summary": "Fix token leak",
        "plan_author": "main",
        "executor_plan": {"note": "plan"},
        "debate_repo_map": repo_map,
        "plan_debate_log": [],
    }
    p_ch = debate_engine.build_debate_prompt(board, "challenger")
    p_hl = debate_engine.build_debate_prompt(board, "helper")
    assert (len(p_ch) - len(repo_map)) < 4200
    assert (len(p_hl) - len(repo_map)) < 3200
    assert "NEEDS_CONTEXT:" in p_ch
    assert "NEEDS_CONTEXT:" not in p_hl
    assert '"proposed_changes":' not in p_hl


def test_checklist_scoring_and_correlation(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_cost_report.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    good = (
        "Edit src/frostbyte/cost_report.py in build_cost_report(). "
        "VERIFY: pytest tests/test_cost_report.py -k test_ok"
    )
    res = bench.score_checklist("t01", good, repo=tmp_path)
    assert res["score"] == 3 and res["max"] == 3
    assert res["checks"] == {"file": True, "symbol": True, "verify": True}

    bad_verify = "Edit src/frostbyte/cost_report.py. VERIFY: pytest tests/test_does_not_exist.py -k x"
    res2 = bench.score_checklist("t01", bad_verify, repo=tmp_path)
    assert res2["score"] == 1
    assert res2["checks"] == {"file": True, "symbol": False, "verify": False}

    # Unknown task returns max=0 safely.
    assert bench.score_checklist("t99", good, repo=tmp_path)["max"] == 0

    # Empty records and zero-variance inputs must not raise ZeroDivisionError.
    empty = bench.summarize_checklist([], repo=tmp_path)
    assert empty["n_pairs"] == 0 and empty["overall_pearson_r"] is None
    assert bench._pearson([1, 1, 1], [2, 3, 4]) is None
    assert bench._spearman([1, 2], [2, 3]) is None

    # Monotonic synthetic correlation -> r = 1.0, rho = 1.0.
    recs = [
        {
            "id": "t01",
            "arms": {
                "A": {"text": "nothing"},
                "B": {"text": "cost_report.py"},
                "C": {"text": good},
            },
            "judging": {
                "judgments": [{
                    "valid": True,
                    "scores": {
                        "A": {k: 2 for k in bench.RUBRIC},
                        "B": {k: 3 for k in bench.RUBRIC},
                        "C": {k: 5 for k in bench.RUBRIC},
                    },
                }]
            },
        }
    ]
    agg = bench.summarize_checklist(recs, repo=tmp_path)
    assert agg["n_pairs"] == 3
    assert agg["arm_mean_checklist"] == {"A": 0.0, "B": 1.0, "C": 3.0}
    assert agg["overall_spearman_rho"] == 1.0
    assert agg["overall_pearson_r"] is not None and agg["overall_pearson_r"] > 0.95


def test_helper_reranker_retrieval_only_and_cost_counted(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "config_big.py").write_text(
        "\n".join(f"TIMEOUT_COST_{i} = {i}" for i in range(40)),
        encoding="utf-8",
    )
    (src / "cost_report.py").write_text(
        "def build_cost_report(prompt_bytes_sent):\n    return prompt_bytes_sent\n",
        encoding="utf-8",
    )
    repo_map, cands = bench.build_candidate_chunks(
        "Expose prompt_bytes_sent in cost report", repo=tmp_path
    )
    assert repo_map is not None
    assert len(cands) >= 2
    target_id = next(c["id"] for c in cands if c["rel"].endswith("cost_report.py"))
    assert bench.parse_ranked_ids({"ranked": [target_id, 999, target_id, "bad"]}, {c["id"] for c in cands}) == [target_id]

    seen_prompts = []
    def fake_caller(prompt):
        seen_prompts.append(prompt)
        return {"ranked": [target_id]}, len(prompt), True

    st = bench.State(tmp_path / "s.json")
    ev, meta = bench.rerank_evidence_with_helper(
        "Expose prompt_bytes_sent in cost report",
        max_chars=500,
        repo=tmp_path,
        state=st,
        task_id="t01",
        caller=fake_caller,
    )
    assert "RETRIEVAL-ONLY" in seen_prompts[0]
    assert "cost_report.py" in ev and "build_cost_report" in ev
    assert meta["step"] == "helper-rerank"
    assert meta["ok"] is True
    assert meta["prompt_chars"] == len(seen_prompts[0])
    assert meta["ranked_ids"] == [target_id]
    # Second call hits checkpoint cache without re-invoking caller.
    ev2, meta2 = bench.rerank_evidence_with_helper(
        "Expose prompt_bytes_sent in cost report",
        max_chars=500,
        repo=tmp_path,
        state=st,
        task_id="t01",
        caller=fake_caller,
    )
    assert len(seen_prompts) == 1
    assert ev2 == ev and meta2["prompt_chars"] == meta["prompt_chars"]


def test_heur_evidence_zero_llm_calls(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "config_big.py").write_text(
        "\n".join(f"TIMEOUT_COST_{i} = {i}" for i in range(40)),
        encoding="utf-8",
    )
    (src / "cost_report.py").write_text(
        "def build_cost_report(prompt_bytes_sent):\n    return prompt_bytes_sent\n",
        encoding="utf-8",
    )
    rmap, cands = bench.build_candidate_chunks(
        "Expose prompt_bytes_sent in cost report", repo=tmp_path
    )
    ev = bench.pack_evidence_from_candidates(rmap, cands, [], max_chars=500)
    assert "Repo map:" in ev
    assert "cost_report.py" in ev
    assert "build_cost_report" in ev
    assert len(ev) <= 500
