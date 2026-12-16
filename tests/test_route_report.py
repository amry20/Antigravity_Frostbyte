"""Regression tests for read-only `frostbyte route-report`."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from frostbyte import cli, route_report, web_relay_store


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_missing_relay_dir_is_readonly_and_useful(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "does_not_exist" / "web_relay"
    rep = route_report.build_route_report(missing)

    assert not missing.exists()
    assert not missing.parent.exists()
    assert rep["relay_dir_exists"] is False
    assert rep["status"] == "missing"
    assert rep["summary"]["total_entries"] == 0

    rc_json = cli.main(["route-report", "--relay-dir", str(missing), "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["status"] == "missing"
    assert parsed["relay_dir_exists"] is False

    rc_txt = cli.main(["route-report", "--web-relay-dir", str(missing)])
    assert rc_txt == 0
    out = capsys.readouterr().out
    assert "does not exist yet" in out
    assert not missing.exists()


def test_empty_relay_dir_reports_no_logs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rdir = tmp_path / "web_relay"
    rdir.mkdir()

    rep = route_report.build_route_report(rdir)
    assert rep["relay_dir_exists"] is True
    assert rep["log_present"] is False
    assert rep["status"] == "no_logs"

    rc = cli.main(["route-report", "--relay-dir", str(rdir)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[no_logs]" in out
    assert "auto_route.jsonl" in out


def test_populated_auto_route_log_aggregation_dedup_and_readonly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rdir = tmp_path / "web_relay"
    rdir.mkdir()

    state_path = rdir / "session_state.json"
    state_path.write_text(
        json.dumps(
            {
                "auto_route": True,
                "auto_route_policy": "smart",
                "auto_route_model": "auto",
                "max_web_model": "pro",
                "max_web_effort": "medium",
            }
        ),
        encoding="utf-8",
    )

    # Write real entries via web_relay_store.append_auto_route_log
    web_relay_store.append_auto_route_log(
        {
            "conversation_id": "conv-1",
            "invocation_num": 1,
            "route": "tools",
            "reason": "local_edit",
            "model": "MODE_CATEGORY_FAST",
            "injected": False,
            "prompt_preview": "edit file",
            "router_source": "heuristic",
            "router_model": "router-only-model",
            "outcome": "tools_kept",
            "task_id": "prespin_pending",
            "router_ms": 12,
        },
        base_dir=rdir,
    )
    web_relay_store.append_auto_route_log(
        {
            "conversation_id": "conv-1",
            "invocation_num": 2,
            "route": "web_relay",
            "reason": "deep_review",
            "model": "auto",
            "web_model": "pro",
            "injected": True,
            "prompt_preview": "review architecture",
            "router_source": "helper_llm",
            "router_model": "gemini-3.5-flash-lite",
            "outcome": "dispatched",
            "task_id": "task_aaaa1111bbbb",
            "router_ms": 240,
        },
        base_dir=rdir,
    )
    # Duplicate dispatch sharing the same valid task_id
    web_relay_store.append_auto_route_log(
        {
            "conversation_id": "conv-1",
            "invocation_num": 3,
            "route": "web_relay",
            "reason": "dedup_hit",
            "model": "auto",
            "web_model": "pro",
            "injected": True,
            "prompt_preview": "review architecture",
            "router_source": "helper_llm",
            "router_model": "gemini-3.5-flash-lite",
            "outcome": "deduplicated",
            "task_id": "task_aaaa1111bbbb",
            "router_ms": 8,
        },
        base_dir=rdir,
    )
    # Empty task_id must NOT be counted as duplicate
    web_relay_store.append_auto_route_log(
        {
            "conversation_id": "conv-2",
            "invocation_num": 1,
            "route": "helper_direct",
            "reason": "simple_qa",
            "model": "gemini-3.5-flash-lite",
            "injected": True,
            "prompt_preview": "explain flag",
            "router_source": "helper_llm",
            "helper_error": "timeout",
            "outcome": "helper_direct",
            "task_id": "",
            "router_ms": 100,
        },
        base_dir=rdir,
    )
    # Explicit deduplicated flag without task_id
    log_path = rdir / "auto_route.jsonl"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": "2026-12-16T07:30:00Z",
                    "conversation_id": "conv-2",
                    "invocation_num": 2,
                    "route": "web_relay",
                    "reason": "cached_dispatch",
                    "model": "fast",
                    "injected": True,
                    "outcome": "deduplicated",
                    "deduplicated": True,
                    "task_id": "",
                }
            )
            + "\n"
        )
        fh.write("{corrupt json line\n")

    log_hash_before = _sha256(log_path)
    state_hash_before = _sha256(state_path)

    rep = route_report.build_route_report(rdir, limit=2)
    assert rep["status"] == "ok"
    assert rep["summary"]["total_entries"] == 5
    assert rep["summary"]["corrupt_lines"] == 1
    assert rep["summary"]["unique_conversations"] == 2
    assert rep["summary"]["injected_count"] == 4
    assert rep["summary"]["helper_error_count"] == 1

    # --limit=2 bounds recent_entries only, not aggregations
    assert len(rep["recent_entries"]) == 2
    routes_map = {r["route"]: r["count"] for r in rep["routes"]}
    assert routes_map == {"web_relay": 3, "tools": 1, "helper_direct": 1}

    # Selected models normalized, router_model NOT mixed in
    models_map = {m["model"]: m["count"] for m in rep["selected_models"]}
    assert "router-only-model" not in models_map
    assert models_map["pro"] == 2
    assert models_map["fast"] == 2
    assert models_map["gemini-3.5-flash-lite"] == 1

    # Deduplication: 1 repeated valid task_id + 1 explicit dedup without task_id = 2 total_dedup_hits
    dedup = rep["deduplication"]
    assert dedup["valid_task_id_entries"] == 2
    assert dedup["unique_task_ids"] == 1
    assert dedup["duplicate_task_id_hits"] == 1
    assert dedup["explicit_dedup_hits"] == 2
    assert dedup["total_dedup_hits"] == 2
    assert dedup["placeholder_task_ids"] == {"prespin_pending": 1}

    # CLI JSON & text output
    rc_json = cli.main(["route-report", "--relay-dir", str(rdir), "--limit", "2", "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["summary"]["total_entries"] == 5

    rc_txt = cli.main(["route-report", "--web-relay-dir", str(rdir), "--limit", "2"])
    assert rc_txt == 0
    out = capsys.readouterr().out
    assert "FrostByte Auto-Route Report [ok]" in out
    assert "Dispatch Deduplication:" in out
    assert "task_aaaa1111bbbbx2" in out

    # Invalid --limit
    rc_bad = cli.main(["route-report", "--relay-dir", str(rdir), "--limit", "0"])
    assert rc_bad == 2
    capsys.readouterr()

    # Read-only guarantee
    assert _sha256(log_path) == log_hash_before
    assert _sha256(state_path) == state_hash_before
