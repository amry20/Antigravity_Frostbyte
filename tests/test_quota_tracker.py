"""Unit tests for safe fallbacks in frostbyte.quota_tracker."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frostbyte import quota_tracker
from frostbyte.quota_tracker import (
    CODEX_QUOTA_STATE_FILENAME,
    QUOTA_AUTH_FILENAME,
    QUOTA_HISTORY_FILENAME,
    QUOTA_STATE_FILENAME,
    default_quota_state,
    load_codex_quota_state,
    load_quota_auth,
    load_quota_history,
    load_quota_state,
    merge_quota_state,
)


def test_load_quota_state_missing_returns_default(tmp_path: Path) -> None:
    assert load_quota_state(tmp_path) == default_quota_state()
    assert load_codex_quota_state(tmp_path) == default_quota_state()


@pytest.mark.parametrize(
    "raw_bytes",
    [
        b"",
        b"   \n\t  ",
        b'{"updated_at": "2026-12-16T00:00:00Z", "tier": ',
        b"\xff\xfe\x00\x01corrupt",
        b"[]",
        b'"just a string"',
        b"123",
        b"null",
    ],
)
def test_load_quota_state_empty_or_corrupt_returns_default(
    tmp_path: Path, raw_bytes: bytes
) -> None:
    (tmp_path / QUOTA_STATE_FILENAME).write_bytes(raw_bytes)
    assert load_quota_state(tmp_path) == default_quota_state()

    (tmp_path / CODEX_QUOTA_STATE_FILENAME).write_bytes(raw_bytes)
    assert load_codex_quota_state(tmp_path) == default_quota_state()


def test_load_quota_state_partially_corrupt_preserves_valid_and_sanitizes_bad(
    tmp_path: Path,
) -> None:
    payload = {
        "updated_at": "2026-12-16T01:00:00+00:00",
        "sources_seen": ["cloudcode", 123, None, ""],
        "tier": {
            "id": 999,
            "name": "Pro",
            "credits_remaining": True,
            "credits": ["bad", {"amount": 10}],
        },
        "five_hour": {
            "available": "yes",
            "remaining_pct": 80,
            "used_pct": "bad",
            "reset_at": 12345,
            "buckets": ["invalid", {"bucket_id": "b5h"}],
        },
        "one_week": "corrupt_section",
        "groups": [
            "bad_group",
            {"displayName": "Gemini", "buckets": "not_a_list"},
        ],
        "models": [None, {"model_id": "gemini-2.5-pro"}],
    }
    (tmp_path / QUOTA_STATE_FILENAME).write_text(json.dumps(payload), encoding="utf-8")

    state = load_quota_state(tmp_path)
    defaults = default_quota_state()

    assert state["updated_at"] == "2026-12-16T01:00:00+00:00"
    assert state["sources_seen"] == ["cloudcode"]
    assert state["tier"]["id"] == defaults["tier"]["id"]
    assert state["tier"]["name"] == "Pro"
    assert state["tier"]["credits_remaining"] is None
    assert state["tier"]["credits"] == [{"amount": 10}]

    assert state["five_hour"]["available"] is False
    assert state["five_hour"]["remaining_pct"] == 80.0
    assert state["five_hour"]["used_pct"] is None
    assert state["five_hour"]["reset_at"] == ""
    assert state["five_hour"]["buckets"] == [{"bucket_id": "b5h"}]

    assert state["one_week"] == defaults["one_week"]
    assert state["groups"] == [{"displayName": "Gemini", "buckets": []}]
    assert state["models"] == [{"model_id": "gemini-2.5-pro"}]


def test_merge_quota_state_handles_partially_corrupt_existing() -> None:
    corrupt_existing = {
        "tier": "not_a_dict",
        "five_hour": {"buckets": "bad", "available": "nope"},
        "groups": [{"displayName": "G1", "buckets": "bad"}],
        "models": [123, "bad"],
    }
    merged = merge_quota_state(
        corrupt_existing,
        {
            "source": "test",
            "captured_at": "2026-12-16T01:00:00+00:00",
            "groups": [
                {
                    "displayName": "Gemini",
                    "buckets": [
                        {
                            "bucket_id": "g_5h",
                            "display_name": "Gemini 5h",
                            "remaining_pct": 75.0,
                            "used_pct": 25.0,
                            "reset_at": "2026-12-16T05:00:00+00:00",
                            "window": "5h",
                        }
                    ],
                }
            ],
        },
    )
    assert merged["sources_seen"] == ["test"]
    assert merged["five_hour"]["available"] is True
    assert merged["five_hour"]["remaining_pct"] == 75.0


def test_load_quota_state_auth_and_history_handle_os_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom_dict(_path: Path) -> dict | None:
        raise OSError("disk read failed")

    def _boom_jsonl(_path: Path, limit: int | None = None) -> list:
        del limit
        raise OSError("disk read failed")

    monkeypatch.setattr(quota_tracker, "read_json_dict", _boom_dict)
    monkeypatch.setattr(quota_tracker, "read_jsonl", _boom_jsonl)

    assert load_quota_state(tmp_path) == default_quota_state()
    assert load_quota_auth(tmp_path) == {}
    assert load_quota_history(tmp_path) == []

    (tmp_path / QUOTA_AUTH_FILENAME).write_text("{bad", encoding="utf-8")
    (tmp_path / QUOTA_HISTORY_FILENAME).write_text("{bad\n", encoding="utf-8")
    monkeypatch.undo()
    assert load_quota_auth(tmp_path) == {}
    assert load_quota_history(tmp_path) == []


def test_quota_report_missing_corrupt_and_never_captured(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from frostbyte.quota_tracker import build_quota_report, format_quota_report

    mitm_dir = tmp_path / "mitm"
    relay_dir = tmp_path / "web_relay"
    mitm_dir.mkdir()
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)

    # 1. Missing quota_state.json
    rep_missing = build_quota_report(mitm_dir, web_relay_dir=relay_dir, now_ts=now)
    assert rep_missing["capture_status"] == "missing"
    assert rep_missing["five_hour"]["remaining_pct"] is None
    assert rep_missing["one_week"]["remaining_pct"] is None
    assert rep_missing["accounts"] and rep_missing["accounts"][0]["account_id"] == "default"
    txt_missing = format_quota_report(rep_missing)
    assert "[MISSING]" in txt_missing
    assert "n/a (missing)" in txt_missing

    # 2. Corrupt quota_state.json
    (mitm_dir / QUOTA_STATE_FILENAME).write_bytes(b"\xff\xfe{corrupt")
    rep_corrupt = build_quota_report(mitm_dir, web_relay_dir=relay_dir, now_ts=now)
    assert rep_corrupt["capture_status"] == "corrupt"
    assert rep_corrupt["five_hour"]["remaining_pct"] is None
    txt_corrupt = format_quota_report(rep_corrupt)
    assert "[CORRUPT]" in txt_corrupt
    assert "n/a (corrupt)" in txt_corrupt

    # 3. Never captured (default_quota_state on disk)
    (mitm_dir / QUOTA_STATE_FILENAME).write_text(json.dumps(default_quota_state()), encoding="utf-8")
    rep_never = build_quota_report(mitm_dir, web_relay_dir=relay_dir, now_ts=now)
    assert rep_never["capture_status"] == "never_captured"
    txt_never = format_quota_report(rep_never)
    assert "[NEVER_CAPTURED]" in txt_never
    assert "n/a (never_captured)" in txt_never


def test_quota_report_fresh_stale_expired_and_multi_account(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from frostbyte import web_relay_store
    from frostbyte.quota_tracker import build_quota_report, format_quota_report

    mitm_dir = tmp_path / "mitm"
    relay_dir = tmp_path / "web_relay"
    mitm_dir.mkdir()

    # Register two Web Relay accounts: acct_a (active), acct_b (inactive)
    web_relay_store.save_cookie("SID=a", base_dir=relay_dir, account_id="acct_a")
    web_relay_store.save_cookie("SID=b", base_dir=relay_dir, account_id="acct_b")
    web_relay_store.update_state(
        {"account_email": "alpha@example.com", "logged_in": True},
        base_dir=relay_dir,
        account_id="acct_a",
    )
    web_relay_store.update_state(
        {"account_email": "beta@example.com", "logged_in": True},
        base_dir=relay_dir,
        account_id="acct_b",
    )
    web_relay_store.set_active_account("acct_a", base_dir=relay_dir)

    state = {
        "updated_at": "2026-12-16T11:30:00+00:00",
        "sources_seen": ["fetchAvailableModels"],
        "tier": {
            "id": "g1-pro-tier",
            "name": "Google AI Pro",
            "project": "aicode-consumers",
            "credits_remaining": 42,
            "credits": [],
        },
        "five_hour": {
            "available": True,
            "remaining_pct": 55.5,
            "used_pct": 44.5,
            "reset_at": "2026-12-16T14:00:00+00:00",
            "label": "Gemini 3 Flash",
            "source": "fetchAvailableModels",
        },
        "one_week": {
            "available": True,
            "remaining_pct": 88.0,
            "used_pct": 12.0,
            "reset_at": "2026-12-22T12:00:00+00:00",
            "label": "Weekly Limit",
            "source": "retrieveUserQuotaSummary",
        },
    }
    (mitm_dir / QUOTA_STATE_FILENAME).write_text(json.dumps(state), encoding="utf-8")

    # Fresh check
    now_fresh = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    rep_fresh = build_quota_report(mitm_dir, web_relay_dir=relay_dir, now_ts=now_fresh)
    assert rep_fresh["capture_status"] == "fresh"
    assert rep_fresh["stale"] is False
    assert rep_fresh["tier"]["name"] == "Google AI Pro"
    assert rep_fresh["tier"]["credits_remaining"] == 42
    by_id = {a["account_id"]: a for a in rep_fresh["accounts"]}
    assert by_id["acct_a"]["is_active"] is True
    assert by_id["acct_a"]["quota_linked"] is True
    assert by_id["acct_a"]["five_hour"]["remaining_pct"] == 55.5
    assert by_id["acct_b"]["is_active"] is False
    assert by_id["acct_b"]["quota_linked"] is False
    assert by_id["acct_b"]["five_hour"] is None

    txt_fresh = format_quota_report(rep_fresh)
    assert "[FRESH" in txt_fresh
    assert "Google AI Pro (g1-pro-tier)" in txt_fresh
    assert "credits=42" in txt_fresh
    assert "55.5% left (44.5% used)" in txt_fresh
    assert "88.0% left (12.0% used)" in txt_fresh
    assert "not captured for inactive account" in txt_fresh

    # Stale / expired check (past 5h reset_at)
    now_expired = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
    rep_stale = build_quota_report(mitm_dir, web_relay_dir=relay_dir, now_ts=now_expired)
    assert rep_stale["capture_status"] == "stale"
    assert rep_stale["stale"] is True
    assert rep_stale["five_hour"]["expired"] is True
    txt_stale = format_quota_report(rep_stale)
    assert "[STALE" in txt_stale
    assert "[EXPIRED]" in txt_stale


def test_quota_report_sanitizes_nan_inf_and_cli_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from frostbyte import cli

    data_dir = tmp_path / "data"
    mitm_dir = data_dir / "mitm"
    mitm_dir.mkdir(parents=True)
    # Write JSON with NaN and out-of-range percentages
    (mitm_dir / QUOTA_STATE_FILENAME).write_text(
        '{"updated_at": "2099-01-01T00:00:00Z", '
        '"five_hour": {"available": true, "remaining_pct": NaN, "used_pct": 150.0}, '
        '"one_week": {"available": true, "remaining_pct": -10.0, "used_pct": Infinity}}',
        encoding="utf-8",
    )

    rc = cli.main(["quota-report", "--mitm-dir", str(mitm_dir), "--web-relay-dir", str(data_dir / "web_relay"), "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["five_hour"]["available"] is False
    assert parsed["five_hour"]["remaining_pct"] is None
    assert parsed["one_week"]["available"] is False
    assert parsed["one_week"]["used_pct"] is None

    rc_txt = cli.main(["quota-report", "--mitm-dir", str(mitm_dir), "--web-relay-dir", str(data_dir / "web_relay")])
    assert rc_txt == 0
    txt = capsys.readouterr().out
    assert "Gemini Quota Report" in txt

    # Partial window (remaining_pct only, used_pct omitted) should derive used_pct cleanly
    (mitm_dir / QUOTA_STATE_FILENAME).write_text(
        json.dumps({
            "updated_at": "2099-01-01T00:00:00Z",
            "five_hour": {"available": True, "remaining_pct": 70.0},
            "one_week": {"available": True, "used_pct": 15.0},
        }),
        encoding="utf-8",
    )
    rc_part = cli.main(["quota-report", "--mitm-dir", str(mitm_dir), "--web-relay-dir", str(data_dir / "web_relay")])
    assert rc_part == 0
    txt_part = capsys.readouterr().out
    assert "70.0% left (30.0% used)" in txt_part
    assert "85.0% left (15.0% used)" in txt_part
