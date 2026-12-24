"""Regression tests for read-only `frostbyte codex-report`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from frostbyte import cli, codex_report
from frostbyte.codex_chain_compactor import CHAIN_STATE_FILENAME, CodexChainState


def _write_state_file(mitm_dir: Path, payload: Any) -> Path:
    mitm_dir.mkdir(parents=True, exist_ok=True)
    p = mitm_dir / CHAIN_STATE_FILENAME
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return p


def test_codex_report_missing_dir_is_strictly_readonly(tmp_path: Path, capsys) -> None:
    missing = tmp_path / "does_not_exist"
    rc_json = cli.main(["codex-report", "--mitm-dir", str(missing), "--json"])
    out_json = json.loads(capsys.readouterr().out)
    assert rc_json == 0
    assert out_json["exit_code"] == 0
    assert out_json["status"] == "missing"
    assert out_json["mitm_dir_exists"] is False
    assert out_json["disk_usage"]["total_bytes"] == 0
    assert out_json["summary"]["total_chains"] == 0
    assert not missing.exists()

    rc_txt = cli.main(["codex-report", "--mitm-dir", str(missing)])
    out_txt = capsys.readouterr().out
    assert rc_txt == 0
    assert "Status: missing" in out_txt
    assert "No Codex chains recorded yet." in out_txt
    assert not missing.exists()

    # Requesting a specific conversation when state is missing returns exit_code=1.
    rc_conv = cli.main(["codex-report", "--mitm-dir", str(missing), "--conversation", "conv-1", "--json"])
    out_conv = json.loads(capsys.readouterr().out)
    assert rc_conv == 1
    assert out_conv["found"] is False
    assert out_conv["exit_code"] == 1


def test_codex_report_real_schema_summary_and_conversation(tmp_path: Path, capsys) -> None:
    data_dir = tmp_path / "fb_data"
    mitm_dir = data_dir / "mitm"
    now = 1_750_000_200.0

    st1 = CodexChainState(
        session_pin_key="conv-alpha",
        active_epoch=2,
        model="gpt-5.4",
        transcript=[{"type": "message", "role": "user", "content": "hi"}] * 5,
        delta_turns=3,
        last_prompt_tokens=42_000,
        last_response_id="resp_1",
        last_response_wall=now - 30.0,
        prior_summary="older summary",
        pending_summary={
            "upto_idx": 3,
            "text": "prewarm",
            "model": "gpt-5.4-mini",
            "generated_at": now - 10.0,
            "tokens": 120,
        },
        reset_count=2,
        total_tokens_saved_est=18_000,
        last_touched=now - 25.0,
    )
    st2 = CodexChainState(
        session_pin_key="conv-beta",
        active_epoch=0,
        model="gpt-5.4-mini",
        transcript=[{"type": "message", "role": "user", "content": "yo"}] * 2,
        delta_turns=1,
        last_prompt_tokens=5_000,
        last_response_wall=0.0,
        last_touched=now - 120.0,
    )
    state_path = _write_state_file(
        mitm_dir,
        {
            "conv-alpha": st1.to_persisted_dict(),
            "conv-beta": st2.to_persisted_dict(),
        },
    )

    rep = codex_report.build_codex_report(data_dir=data_dir, limit=1, now=now)
    assert rep["exit_code"] == 0
    assert rep["status"] == "ok"
    assert rep["mode"] == "summary"
    assert rep["disk_usage"]["state_file_bytes"] == state_path.stat().st_size
    assert rep["disk_usage"]["total_bytes"] == state_path.stat().st_size
    assert rep["summary"]["total_chains"] == 2
    assert rep["summary"]["returned_chains"] == 1
    assert rep["summary"]["total_transcript_items"] == 7
    assert rep["summary"]["total_delta_turns"] == 4
    assert rep["summary"]["total_resets"] == 2
    assert rep["summary"]["max_active_epoch"] == 2
    assert rep["summary"]["models"] == ["gpt-5.4", "gpt-5.4-mini"]
    assert rep["summary"]["latest_checkpoint_age_seconds"] == 10.0
    assert rep["summary"]["latest_checkpoint_age"] == "10s"

    # Most recent checkpoint (conv-alpha, 10s ago) is first.
    assert rep["chains"][0]["conversation_id"] == "conv-alpha"
    assert rep["chains"][0]["transcript_items"] == 5
    assert rep["chains"][0]["last_checkpoint_source"] == "pending_summary.generated_at"

    # CLI --data-dir + --conversation exact match
    rc = cli.main(["codex-report", "--data-dir", str(data_dir), "--conversation", "conv-beta", "--json"])
    conv_json = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert conv_json["mode"] == "conversation"
    assert conv_json["found"] is True
    assert conv_json["summary"]["total_chains"] == 1
    assert conv_json["chains"][0]["conversation_id"] == "conv-beta"
    assert conv_json["chains"][0]["model"] == "gpt-5.4-mini"
    assert conv_json["chains"][0]["last_checkpoint_source"] == "last_touched"

    # Unknown conversation -> exit code 1
    rc_miss = cli.main(["codex-report", "--data-dir", str(data_dir), "--conversation", "no-such-conv"])
    out_miss = capsys.readouterr().out
    assert rc_miss == 1
    assert "not found" in out_miss


def test_codex_report_corrupt_truncated_and_nan_json(tmp_path: Path, capsys) -> None:
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir(parents=True)
    state_path = mitm_dir / CHAIN_STATE_FILENAME

    # 1) Truncated mid-write JSON
    state_path.write_text('{"conv-1": {"model": "gpt-5.4", "transcript": [', encoding="utf-8")
    rc = cli.main(["codex-report", "--mitm-dir", str(mitm_dir), "--json"])
    rep = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert rep["exit_code"] == 1
    assert rep["status"] == "corrupt"
    assert rep["disk_usage"]["state_file_bytes"] == state_path.stat().st_size
    assert rep["summary"]["total_transcript_items"] is None

    # 2) Non-finite NaN constant rejected
    state_path.write_text('{"conv-1": {"last_touched": NaN}}', encoding="utf-8")
    rc_nan = cli.main(["codex-report", "--mitm-dir", str(mitm_dir), "--json"])
    rep_nan = json.loads(capsys.readouterr().out)
    assert rc_nan == 1
    assert rep_nan["status"] == "corrupt"
    assert "non-finite" in (rep_nan["error"] or "")

    # 3) Empty whitespace file
    state_path.write_text("   \n", encoding="utf-8")
    rc_empty = cli.main(["codex-report", "--mitm-dir", str(mitm_dir)])
    txt_empty = capsys.readouterr().out
    assert rc_empty == 1
    assert "Status: corrupt" in txt_empty


def test_codex_report_old_schema_mismatch_does_not_mislead(tmp_path: Path, capsys) -> None:
    mitm_dir = tmp_path / "mitm"
    _write_state_file(
        mitm_dir,
        {
            "legacy-conv": {
                "model": 12345,
                "transcript": "legacy-string-instead-of-list",
                "delta_turns": True,
                "active_epoch": "v1",
                "reset_count": -3,
                "last_touched": "2026-01-01T00:00:00Z",
            },
            "bad-entry": ["not", "a", "dict"],
        },
    )

    rc = cli.main(["codex-report", "--mitm-dir", str(mitm_dir), "--json"])
    rep = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert rep["status"] == "ok"
    assert rep["summary"]["invalid_entries"] == 1
    assert rep["summary"]["schema_warning_chains"] == 1
    chain = rep["chains"][0]
    assert chain["schema_ok"] is False
    assert chain["model"] is None
    assert chain["transcript_items"] is None
    assert chain["delta_turns"] is None
    assert chain["active_epoch"] is None
    assert chain["reset_count"] is None
    assert chain["last_checkpoint_at"] is None
    assert chain["last_checkpoint_age"] == "unknown"

    rc_txt = cli.main(["codex-report", "--mitm-dir", str(mitm_dir)])
    txt = capsys.readouterr().out
    assert rc_txt == 1
    assert "[SCHEMA_WARN]" in txt
    assert "items=unknown" in txt
    assert "[INVALID] bad-entry" in txt


def test_codex_report_concurrent_tmp_write_detected_readonly(tmp_path: Path, capsys) -> None:
    mitm_dir = tmp_path / "mitm"
    st = CodexChainState(session_pin_key="conv-live", model="gpt-5.4", delta_turns=2, last_touched=1_750_000_000.0)
    state_path = _write_state_file(mitm_dir, {"conv-live": st.to_persisted_dict()})
    tmp_file = state_path.with_suffix(".tmp")
    tmp_file.write_text('{"conv-live": {"partial": true', encoding="utf-8")

    rc = cli.main(["codex-report", "--mitm-dir", str(mitm_dir), "--json"])
    rep = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert rep["status"] == "ok"
    assert rep["disk_usage"]["tmp_file_present"] is True
    assert rep["disk_usage"]["tmp_file_bytes"] == tmp_file.stat().st_size
    assert rep["disk_usage"]["total_bytes"] == state_path.stat().st_size + tmp_file.stat().st_size
    assert any("concurrent_write_in_progress" in w for w in rep["warnings"])
    assert tmp_file.exists()


def test_codex_report_cli_arg_validation(tmp_path: Path, capsys) -> None:
    rc_lim = cli.main(["codex-report", "--mitm-dir", str(tmp_path), "--limit", "0"])
    err_lim = capsys.readouterr().err
    assert rc_lim == 2
    assert "--limit" in err_lim

    rc_conv = cli.main(["codex-report", "--mitm-dir", str(tmp_path), "--conversation", "   "])
    err_conv = capsys.readouterr().err
    assert rc_conv == 2
    assert "--conversation" in err_conv


def test_codex_rollout_attributes_proxy_usage_by_response_id(tmp_path: Path, capsys) -> None:
    rollout = tmp_path / "rollout.jsonl"
    proxy = tmp_path / "usage.jsonl"
    records = [
        {
            "type": "token_usage_record",
            "payload": {
                "thread_id": "thread_fixture",
                "turn_id": turn,
                "response_id": response,
                "usage": {"input_tokens": 200, "cached_input_tokens": 120},
            },
        }
        for turn, response in (
            ("turn_one", "resp_matched"),
            ("turn_one", "resp_unmatched"),
            ("turn_two", "resp_ambiguous"),
        )
    ]
    rollout.write_text("\n".join(map(json.dumps, [*records, records[0]])), encoding="utf-8")
    proxy_rows = [
        {
            "codex_response_id": response,
            "prompt_tokens": 200,
            "cached_tokens": 120,
            "wire_rewritten": True,
            "req_bytes": 1000,
            "wire_req_bytes": 400,
        }
        for response in ("resp_wrong", "resp_matched", "resp_ambiguous", "resp_ambiguous")
    ]
    proxy.write_text("\n".join(map(json.dumps, proxy_rows)), encoding="utf-8")

    assert cli.main(["codex-report", "--rollout", str(rollout), "--mitm-dir", str(tmp_path), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["totals"] == {
        "responses": 3,
        "input_tokens": 600,
        "cached_input_tokens": 360,
        "matched_responses": 1,
        "ambiguous_responses": 1,
        "matched_input_tokens": 200,
        "matched_cached_input_tokens": 120,
        "token_count_mismatches": 0,
        "wire_rewritten_responses": 1,
        "matched_byte_pairs": 1,
        "matched_request_bytes": 1000,
        "matched_wire_request_bytes": 400,
    }
    assert [(turn["turn_id"], turn["matched_responses"]) for turn in report["turns"]] == [
        ("turn_one", 1),
        ("turn_two", 0),
    ]
