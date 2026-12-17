from __future__ import annotations

import json
from pathlib import Path

import pytest

from frostbyte import cli, relay_audit, web_relay_store


def _write_task(tdir: Path, task_id: str, payload: dict) -> Path:
    tdir.mkdir(parents=True, exist_ok=True)
    p = tdir / f"{task_id}.json"
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p


def test_record_web_relay_usage_tracks_skipped_separately_from_failed(tmp_path: Path) -> None:
    u1 = web_relay_store.record_web_relay_usage(
        model="fast",
        status="skipped",
        prompt_chars=120,
        output_chars=0,
        elapsed=0.0,
        stderr="relay_lock_busy:r1:advisory_skip",
        base_dir=tmp_path,
    )
    assert u1["total_requests"] == 1
    assert u1["skipped_requests"] == 1
    assert u1["failed_requests"] == 0
    assert u1["completed_requests"] == 0
    assert u1["by_model"]["fast"]["skipped"] == 1
    assert u1["by_model"]["fast"].get("failed", 0) == 0

    u2 = web_relay_store.record_web_relay_usage(
        model="fast",
        status="failed",
        prompt_chars=120,
        output_chars=0,
        elapsed=5.0,
        stderr="sidecar_http_502",
        base_dir=tmp_path,
    )
    assert u2["total_requests"] == 2
    assert u2["skipped_requests"] == 1
    assert u2["failed_requests"] == 1
    assert u2["by_model"]["fast"]["skipped"] == 1
    assert u2["by_model"]["fast"]["failed"] == 1


def test_relay_audit_strictly_separates_advisory_skip_from_real_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_relay_store, "_is_pid_alive", lambda pid: int(pid) == 424242)
    tdir = tmp_path / "tasks"

    # 1. Completed normally
    _write_task(
        tdir,
        "task_ok1",
        {
            "task_id": "task_ok1",
            "status": "completed",
            "purpose": "plan",
            "account_id": "acct_a",
            "model": "pro",
            "display_text": "Solid architecture plan.",
            "updated_at": "2026-12-17T04:00:00Z",
        },
    )
    # 2. Advisory skipped due to busy lock (mid_task_check)
    _write_task(
        tdir,
        "task_skip1",
        {
            "task_id": "task_skip1",
            "status": "skipped",
            "purpose": "mid_task_check",
            "account_id": "acct_a",
            "model": "fast",
            "errors": [{"message": "relay_lock_busy:r1:advisory_skip"}],
            "updated_at": "2026-12-17T04:01:00Z",
        },
    )
    # 3. Advisory consult that recorded failed with relay_lock_busy (legacy shape) -> still classified as advisory_busy
    _write_task(
        tdir,
        "task_skip2",
        {
            "task_id": "task_skip2",
            "status": "failed",
            "purpose": "consult",
            "account_id": "acct_b",
            "model": "fast",
            "errors": [{"message": "relay_lock_busy:r1:waited_5s"}],
            "updated_at": "2026-12-17T04:02:00Z",
        },
    )
    # 4. Real Gemini/sidecar failure
    _write_task(
        tdir,
        "task_fail1",
        {
            "task_id": "task_fail1",
            "status": "failed",
            "purpose": "mid_task_check",
            "account_id": "acct_a",
            "model": "fast",
            "errors": [{"message": "sidecar_http_502: bad gateway"}],
            "updated_at": "2026-12-17T04:03:00Z",
        },
    )
    # 5. Timed out
    _write_task(
        tdir,
        "task_to1",
        {
            "task_id": "task_to1",
            "status": "timed_out",
            "timed_out": True,
            "purpose": "post_fix_review",
            "account_id": "acct_a",
            "model": "pro",
            "errors": [{"message": "Task exceeded waiter timeout (180s)."}],
            "updated_at": "2026-12-17T04:04:00Z",
        },
    )
    # 6. Canned Gemini error disguised as completed
    _write_task(
        tdir,
        "task_canned1",
        {
            "task_id": "task_canned1",
            "status": "completed",
            "purpose": "plan",
            "account_id": "acct_b",
            "model": "pro",
            "display_text": "I seem to be encountering an error. Can I try something else for you?",
            "updated_at": "2026-12-17T04:05:00Z",
        },
    )
    # 7. Cancelled
    _write_task(
        tdir,
        "task_cancel1",
        {
            "task_id": "task_cancel1",
            "status": "cancelled",
            "cancelled": True,
            "purpose": "consult",
            "account_id": "acct_a",
            "model": "fast",
            "updated_at": "2026-12-17T04:06:00Z",
        },
    )
    # 8. Active running (alive PID, recent)
    _write_task(
        tdir,
        "task_run_ok",
        {
            "task_id": "task_run_ok",
            "status": "running",
            "owner_pid": 424242,
            "purpose": "debate",
            "account_id": "acct_a",
            "model": "pro",
            "updated_at": "2026-12-17T04:09:50Z",
        },
    )
    # 9. Orphaned running (dead PID)
    _write_task(
        tdir,
        "task_run_dead",
        {
            "task_id": "task_run_dead",
            "status": "running",
            "owner_pid": 999999,
            "purpose": "debate",
            "account_id": "acct_a",
            "model": "pro",
            "text": "partial output",
            "updated_at": "2026-12-17T04:00:00Z",
        },
    )

    # Write auto_route.jsonl
    (tmp_path / "auto_route.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"outcome": "dispatched", "route": "web_relay"}),
                json.dumps({"outcome": "skipped", "reason": "relay_lock_busy:advisory_skip"}),
                json.dumps({"outcome": "failed", "reason": "sidecar_unreachable"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    now_ts = 1797480600.0  # 2026-12-17T04:10:00Z
    report = relay_audit.build_relay_audit_report(base_dir=tmp_path, limit=0, now=now_ts)

    s = report["summary"]
    assert s["total"] == 9
    assert s["completed"] == 1
    assert s["skipped_advisory_busy"] == 2
    assert s["failed_gemini_sidecar"] == 3
    assert s["timed_out"] == 1
    assert s["canned_error_completed"] == 1
    assert s["cancelled"] == 1
    assert s["running_active"] == 1
    assert s["running_orphaned"] == 1

    # By purpose verification
    assert report["by_purpose"]["mid_task_check"]["skipped_advisory_busy"] == 1
    assert report["by_purpose"]["mid_task_check"]["failed_gemini_sidecar"] == 1
    assert report["by_purpose"]["consult"]["skipped_advisory_busy"] == 1
    assert report["by_purpose"]["consult"]["cancelled"] == 1
    assert report["by_purpose"]["debate"]["running_active"] == 1
    assert report["by_purpose"]["debate"]["running_orphaned"] == 1

    # Auto-route log summary
    assert report["auto_route"]["total_entries"] == 3
    assert report["auto_route"]["advisory_skip_count"] == 1
    assert report["auto_route"]["failed_count"] == 1

    # Read-only guarantee: orphaned task must NOT be mutated on disk
    raw_dead = json.loads((tdir / "task_run_dead.json").read_text(encoding="utf-8"))
    assert raw_dead["status"] == "running"


def test_relay_audit_readonly_on_missing_dir(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    report = relay_audit.build_relay_audit_report(base_dir=missing)
    assert report["relay_dir_exists"] is False
    assert report["audit_status"] == "empty"
    assert report["summary"]["total"] == 0
    assert not missing.exists()


def test_cli_relay_audit_json_limit_and_strict(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tdir = tmp_path / "tasks"
    _write_task(
        tdir,
        "task_a",
        {
            "task_id": "task_a",
            "status": "skipped",
            "purpose": "mid_task_check",
            "errors": [{"message": "relay_lock_busy:r1:advisory_skip"}],
        },
    )
    _write_task(
        tdir,
        "task_b",
        {
            "task_id": "task_b",
            "status": "failed",
            "purpose": "plan",
            "errors": [{"message": "sidecar_down"}],
        },
    )

    rc = cli.main(["relay-audit", "--web-relay-dir", str(tmp_path), "--json", "--limit", "2"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["summary"]["skipped_advisory_busy"] == 1
    assert out["summary"]["failed_gemini_sidecar"] == 1

    rc_strict = cli.main(["relay-audit", "--web-relay-dir", str(tmp_path), "--strict"])
    assert rc_strict == 1
    text_out = capsys.readouterr().out
    assert "skipped(advisory_busy)=1" in text_out
    assert "failed(gemini/sidecar)=1" in text_out
