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
