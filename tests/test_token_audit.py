"""Regression tests for `frostbyte token-audit` (Bagian A) and relay token optimizations (Bagian B)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from frostbyte import cli, collab_blackboard as cb, debate_engine, token_audit


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _sample_turn(actor: str, stance: str, *, what_if: list[dict[str, str]] | None = None) -> dict[str, object]:
    return {
        "schema": "fb.debate.turn.v1",
        "round": 1,
        "actor": actor,
        "stance": stance,
        "plan_hash": "plan-opt-1",
        "summary": f"{actor} {stance} summary",
        "reasoning": [f"{actor} grounded check on src/frostbyte/cli.py:1-10"],
        "evidence": [{"kind": "file", "ref": "src/frostbyte/cli.py:1-10", "claim": "ok", "verified": True}],
        "what_if_risks": what_if
        if what_if is not None
        else [{"id": "wi-1", "scenario": "Empty dir", "trigger": "missing", "impact": "low", "mitigation": "return empty"}],
        "contract": [{"type": "flag", "name": "--limit", "value": "bounded"}],
        "contract_confirmed": ["--limit"],
        "confidence": 0.9,
    }


def test_token_audit_aggregates_categories_and_relay_tasks(tmp_path: Path) -> None:
    data_dir = tmp_path / "fb_data"
    collab_dir = data_dir / "collab"
    relay_dir = data_dir / "web_relay"
    sid = "sess-audit-1"

    _write_json(
        collab_dir / f"{sid}.json",
        {
            "session_key": sid,
            "plan_hash": "plan-opt-1",
            "debate_status": "converged",
            "goal_summary": "Audit tokens",
            "updated_at": 1000.0,
            "debate_budget": {"chars_used": 2500, "provider_calls": 3, "started_at": 900.0},
            "debate_context_budget": {"chars_used": 1800, "slices_used": 2},
            "debate_repo_map": "src/frostbyte/cli.py (100L): main@L1",
            "debate_agreed_contract": [{"type": "flag", "name": "--limit", "value": "bounded"}],
        },
    )
    tpath = collab_dir / "debate" / f"{sid}.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    turns = [
        _sample_turn("web_relay", "propose"),
        _sample_turn("helper", "accept"),
    ]
    tpath.write_text("\n".join(json.dumps(t) for t in turns) + "\n", encoding="utf-8")

    _write_json(
        relay_dir / "tasks" / "t1.json",
        {
            "task_id": "t1",
            "purpose": "",
            "model": "fast",
            "status": "completed",
            "created_at": 910.0,
            "prompt": "You are the Web Relay PROPOSER.\nplan_hash=plan-opt-1\nRepo Map (x):\n[FrostByte Debate Packet | plan_hash=plan-opt-1]",
            "text": '{"stance":"propose"}',
        },
    )
    _write_json(
        relay_dir / "tasks" / "t2.json",
        {
            "task_id": "t2",
            "purpose": "",
            "model": "fast",
            "status": "completed",
            "created_at": 920.0,
            "prompt": f"[FrostByte Debate | DELTA turn | plan_hash=plan-opt-1 | fb_sid={sid}]\nNew since your last turn:",
            "text": '{"stance":"accept"}',
        },
    )

    rep = token_audit.build_token_audit_report(data_dir=data_dir, limit=5)
    assert rep["exit_code"] == 0
    assert rep["sessions_scanned"] == 1
    assert rep["total_turns"] == 2
    cats = rep["totals_by_category"]
    assert cats["initial_packet_chars"] > 0
    assert cats["delta_turn_chars"] > 0
    assert cats["context_slices_chars"] == 1800
    assert cats["what_if_risks_chars"] > 0
    assert cats["contract_chars"] > 0
    assert cats["reasoning_chars"] > 0
    assert rep["avg_chars_per_turn"] > 0.0
    assert rep["relay_summary"]["initial_packet_tasks"] == 1
    assert rep["relay_summary"]["delta_turn_tasks"] == 1
    json.dumps(rep, allow_nan=False)


def test_token_audit_readonly_missing_and_corrupt_safe(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does_not_exist"
    rep_empty = token_audit.build_token_audit_report(data_dir=missing_dir, limit=5)
    assert rep_empty["exit_code"] == 0
    assert rep_empty["sessions_scanned"] == 0
    assert not missing_dir.exists()

    data_dir = tmp_path / "corrupt_data"
    collab_dir = data_dir / "collab"
    relay_dir = data_dir / "web_relay"
    collab_dir.mkdir(parents=True)
    (collab_dir / "debate").mkdir(parents=True)
    (relay_dir / "tasks").mkdir(parents=True)

    (collab_dir / "bad-board.json").write_text("{truncated json", encoding="utf-8")
    (collab_dir / "debate" / "bad-board.jsonl").write_text(
        json.dumps(_sample_turn("web_relay", "propose")) + "\n{corrupt_line\n",
        encoding="utf-8",
    )
    (collab_dir / "legacy-sess.json").write_text(json.dumps({"session_key": "legacy-sess"}), encoding="utf-8")
    (relay_dir / "tasks" / "bad_task.json").write_text("{bad", encoding="utf-8")

    rep = token_audit.build_token_audit_report(data_dir=data_dir, limit=10)
    assert rep["exit_code"] == 0
    assert rep["corrupt_boards"] == 1
    assert rep["corrupt_transcript_lines"] == 1
    assert rep["relay_summary"]["corrupt_tasks"] == 1
    by_sid = {s["session_key"]: s for s in rep["sessions"]}
    assert "legacy-sess" in by_sid
    assert "debate_budget" in by_sid["legacy-sess"]["missing_fields"]
    json.dumps(rep, allow_nan=False)


def test_token_audit_cli_flags_and_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    data_dir = tmp_path / "cli_data"
    _write_json(data_dir / "collab" / "s1.json", {"session_key": "s1", "updated_at": 10.0})
    _write_json(data_dir / "collab" / "s2.json", {"session_key": "s2", "updated_at": 20.0})

    monkeypatch.setattr(sys, "argv", ["frostbyte", "token-audit", "--data-dir", str(data_dir), "--limit", "1", "--json"])
    assert cli.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["sessions_scanned"] == 1
    assert out["sessions"][0]["session_key"] == "s2"

    monkeypatch.setattr(sys, "argv", ["frostbyte", "token-audit", "--data-dir", str(data_dir), "--session", "s1", "--json"])
    assert cli.main() == 0
    out_s1 = json.loads(capsys.readouterr().out)
    assert out_s1["sessions_scanned"] == 1
    assert out_s1["sessions"][0]["session_key"] == "s1"

    monkeypatch.setattr(sys, "argv", ["frostbyte", "token-audit", "--limit", "0"])
    assert cli.main() == 2
    capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["frostbyte", "token-audit", "--session", "../bad"])
    assert cli.main() == 2


def test_opt_repo_map_caps_unrelated_tail_preserving_matched(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "src" / "pkg").mkdir(parents=True)
    for i in range(4):
        (ws / "src" / "pkg" / f"token_mod_{i}.py").write_text(f"def token_fn_{i}():\n    return {i}\n", encoding="utf-8")
    for i in range(30):
        (ws / "src" / "pkg" / f"unrelated_{i:02d}.py").write_text(
            f"def unrelated_fn_{i}():\n    return {i}\n", encoding="utf-8"
        )

    out_with_kw = debate_engine.build_repo_map(ws, goal_keywords=["token"])
    out_no_kw = debate_engine.build_repo_map(ws, goal_keywords=None)

    for i in range(4):
        assert f"token_mod_{i}.py" in out_with_kw
    assert "more modules; use NEEDS_CONTEXT: GLOB:" in out_with_kw
    assert len(out_with_kw) < len(out_no_kw)


def test_opt_format_plan_debate_log_dedupes_repeated_what_if() -> None:
    repeated = [
        {"id": "wi-1", "scenario": "Empty collab dir causes crash", "mitigation": "Return empty report"},
        {"id": "wi-2", "scenario": "Corrupt JSONL line", "mitigation": "Skip and count"},
    ]
    board = {
        "plan_debate_log": [
            {
                "round": 1,
                "role": "reviewer",
                "vote": "agree",
                "note": "Initial proposal",
                "what_if_risks": repeated,
            },
            {
                "round": 2,
                "role": "helper",
                "vote": "agree",
                "note": "Verified",
                "what_if_risks": [
                    *repeated,
                    {"id": "wi-3", "scenario": "Non-finite float in ratio", "mitigation": "Sanitize float"},
                ],
            },
        ]
    }
    formatted = cb.format_plan_debate_log(board)
    assert formatted.count("Empty collab dir causes crash") == 1
    assert formatted.count("Corrupt JSONL line") == 1
    assert formatted.count("Non-finite float in ratio") == 1
    # Original board log remains untouched
    assert len(board["plan_debate_log"][1]["what_if_risks"]) == 3


def test_delta_builder_deterministic_and_emits_only_changes() -> None:
    from frostbyte import debate_engine

    base_board = {
        "session_key": "s-det",
        "goal_summary": "Audit and optimize relay context delta",
        "plan_hash": "delta-v1",
        "debate_relay_gen": 3,
        "debate_sidecar_session_id": "ws1:3",
        "debate_gemini_cid": "cid-abc",
        "debate_repo_map": "src/frostbyte/debate_engine.py (1600 lines)\n" * 40,
        "debate_shared_slices": [
            {"ref": "src/frostbyte/a.py:1-50", "content": "def old_fn():\n    return 1\n" * 20}
        ],
        "plan_open_objections": [
            {"id": "obj-1", "severity": "major", "status": "open", "claim": "Old claim"},
        ],
        "debate_agreed_contract": [
            {"type": "spec", "name": "pin_a", "value": "v1"},
        ],
        "plan_debate_log": [
            {"round": 0, "role": "reviewer", "stance": "propose", "note": "Initial plan " * 30, "ts": "2026-12-17T10:00:00Z"},
        ],
    }
    marker = debate_engine._context_fingerprint(base_board)

    next_board = {
        **base_board,
        "debate_shared_slices": [
            *base_board["debate_shared_slices"],
            {"ref": "src/frostbyte/b.py:10-20", "content": "def new_fn(): return 2"},
        ],
        "plan_open_objections": [
            {"id": "obj-1", "severity": "major", "status": "resolved", "claim": "Old claim"},
            {"id": "obj-2", "severity": "blocker", "status": "open", "claim": "New blocker claim"},
        ],
        "debate_agreed_contract": [
            {"type": "spec", "name": "pin_a", "value": "v2-revised"},
            {"type": "file", "name": "pin_b", "value": "tests/test_token_audit.py"},
        ],
        "plan_debate_log": [
            *base_board["plan_debate_log"],
            {"round": 1, "role": "helper", "stance": "counter", "note": "Raised obj-2", "ts": "2026-12-17T10:01:00Z"},
        ],
        "debate_ctx_marker": marker,
    }

    p1 = debate_engine.build_debate_prompt(next_board, "web_relay")
    p2 = debate_engine.build_debate_prompt(next_board, "web_relay")
    assert p1 == p2  # deterministic
    assert "DELTA turn" in p1
    assert "obj-2" in p1
    assert "Resolved objection IDs: obj-1" in p1
    assert "pin_a = v2-revised" in p1
    assert "pin_b = tests/test_token_audit.py" in p1
    assert "src/frostbyte/b.py:10-20" in p1
    assert "src/frostbyte/a.py:1-50" not in p1

    metrics = debate_engine.measure_delta_savings(next_board, "web_relay")
    assert metrics["mode"] == "delta"
    assert metrics["prompt_chars"] < metrics["full_prompt_chars"]
    assert metrics["saving_pct"] > 30.0


def test_delta_full_resend_on_session_change_rollover_and_stale_guard() -> None:
    from frostbyte import debate_engine

    board = {
        "session_key": "s-rst",
        "goal_summary": "g",
        "plan_hash": "p1",
        "debate_relay_gen": 4,
        "debate_sidecar_session_id": "ws1:4",
        "debate_gemini_cid": "cid-1",
        "plan_open_objections": [{"id": "obj-9", "severity": "major", "status": "open", "claim": "c"}],
        "debate_agreed_contract": [{"type": "spec", "name": "pin_x", "value": "val"}],
        "plan_debate_log": [{"round": 0, "role": "reviewer", "stance": "propose", "note": "p", "ts": "2026-12-17T10:00:00Z"}],
    }
    marker = debate_engine._context_fingerprint(board)
    board["debate_ctx_marker"] = marker
    assert "DELTA turn" in debate_engine.build_debate_prompt(board, "web_relay")

    # 1. Sidecar session id change -> full resend
    b_sid = {**board, "debate_sidecar_session_id": "ws1:5"}
    assert "DELTA turn" not in debate_engine.build_debate_prompt(b_sid, "web_relay")
    assert debate_engine.measure_delta_savings(b_sid, "web_relay")["fallback_reason"] == "sidecar_session_changed"

    # 2. Gemini CID change -> full resend
    b_cid = {**board, "debate_gemini_cid": "cid-2"}
    assert "DELTA turn" not in debate_engine.build_debate_prompt(b_cid, "web_relay")
    assert debate_engine.measure_delta_savings(b_cid, "web_relay")["fallback_reason"] == "gemini_cid_changed"

    # 3. Sidecar reported fresh chat / rollover -> full resend
    b_fresh = {**board, "debate_relay_fresh_chat": True}
    assert "DELTA turn" not in debate_engine.build_debate_prompt(b_fresh, "web_relay")
    assert debate_engine.measure_delta_savings(b_fresh, "web_relay")["fallback_reason"] == "sidecar_fresh_chat"

    # 4. Stale-delta guard: corrupted contract/open_objections in marker -> full resend
    b_corrupt = {**board, "debate_ctx_marker": {**marker, "contract": "corrupt"}}
    assert "DELTA turn" not in debate_engine.build_debate_prompt(b_corrupt, "web_relay")
    assert debate_engine.measure_delta_savings(b_corrupt, "web_relay")["fallback_reason"] == "stale_guard"


def test_sidecar_headers_capture_cid_and_rollover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json as _json
    import time as _time
    from frostbyte import web_relay_client, web_relay_store

    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)

    def _fake_post_hdrs(url: str, api_key: str, payload: dict, timeout: int, session_id: str = ""):
        body = _json.dumps(
            {
                "id": "chatcmpl-1",
                "model": "gemini-4-hydrogen",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            }
        )
        return 200, body, {"x-gemini-session-id": "cid-fresh-99", "x-gemini-session-rollover": "true"}

    monkeypatch.setattr(web_relay_client, "_sidecar_post_with_headers", _fake_post_hdrs)
    res = web_relay_client._stream_gemini_turn_sidecar(
        prompt="hi",
        model="fast",
        mode_id=None,
        effort="low",
        relay_id="ws1",
        base_dir=tmp_path,
        account_id=None,
        timeout=60,
        deadline=_time.monotonic() + 60,
        cancel_event=None,
        workspace_path=str(tmp_path),
        session_id="ws1:1",
    )
    assert res["ok"] is True
    assert res["summary"]["conversationId"] == "cid-fresh-99"
    assert res["meta"]["gemini_cid"] == "cid-fresh-99"
    assert res["meta"]["sidecar_rollover"] is True
    assert res["meta"]["session_id"] == "ws1:1"


def test_format_plan_debate_log_compacts_older_entries_preserving_exec_evidence() -> None:
    from frostbyte import collab_blackboard as cb

    board = {
        "plan_debate_log": [
            {
                "round": 1,
                "role": "executor",
                "vote": "agree",
                "plan_hash": "h1",
                "note": "Old turn note " + ("x" * 250),
                "reasoning": ["Old verbose reasoning should be omitted"],
                "evidence": [
                    {"kind": "file", "ref": "src/old.py:1-10", "claim": "Old file ref"},
                    {"kind": "test", "ref": "pytest -q", "claim": "1091 passed"},
                ],
                "proposed_changes": [
                    {"file": "src/old.py", "symbol": "fn", "change": "old change", "verify": "pytest"}
                ],
                "responses": [
                    {"objection_id": "obj-1", "disposition": "resolved", "rationale": "Fixed in R1"}
                ],
                "branches": [
                    {"id": "br-open", "status": "open", "idea": "Keep active branch visible"},
                    {"id": "br-pruned", "status": "pruned", "idea": "Pruned branch hidden"},
                ],
                "what_if_risks": [{"scenario": "Old what-if risk", "mitigation": "Old mit"}],
            },
            {
                "round": 2,
                "role": "reviewer",
                "vote": "agree",
                "plan_hash": "h1",
                "note": "Recent R2 note",
                "reasoning": ["Recent R2 reasoning kept"],
                "evidence": [{"kind": "file", "ref": "src/new.py:1-5", "claim": "Recent file ref"}],
                "what_if_risks": [{"scenario": "Recent R2 what-if", "mitigation": "Recent mit"}],
            },
            {
                "round": 3,
                "role": "helper",
                "vote": "agree",
                "plan_hash": "h1",
                "note": "Latest R3 note",
                "reasoning": ["Latest R3 reasoning kept"],
                "evidence": [{"kind": "runtime_log", "ref": "cli", "claim": "Verified"}],
            },
        ]
    }
    formatted = cb.format_plan_debate_log(board, max_entries=6)
    # Older R1 entry is compacted
    assert "Old verbose reasoning should be omitted" not in formatted
    assert "Old file ref" not in formatted
    assert "old change" not in formatted
    assert "Old what-if risk" not in formatted
    assert "br-pruned" not in formatted
    # Older R1 preserves test/runtime_log evidence, response dispositions, and non-pruned branches
    assert "evidence[test]: pytest -q" in formatted
    assert "response obj-1: resolved" in formatted
    assert "branch br-open (open): Keep active branch visible" in formatted
    # Latest 2 entries (R2, R3) keep full detail
    assert "Recent R2 reasoning kept" in formatted
    assert "Recent file ref" in formatted
    assert "Recent R2 what-if" in formatted
    assert "Latest R3 reasoning kept" in formatted
    assert "evidence[runtime_log]: cli" in formatted
    # The human/audit pull channel must stay lossless.
    full = cb.format_plan_debate_log(board, max_entries=50, compact=False)
    assert "Old verbose reasoning should be omitted" in full
    assert "Old file ref" in full
    assert "old change" in full
    assert "Old what-if risk" in full
    assert "br-pruned" in full
    assert len(full) > len(formatted)
