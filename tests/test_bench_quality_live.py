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
    bench.cached_call(st, "k", "p", model="fast", effort="low", relay="r")
    bench.cached_call(st, "k", "p", model="fast", effort="low", relay="r")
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
