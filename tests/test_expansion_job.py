from __future__ import annotations

import json
from pathlib import Path

import pytest

from frostbyte import collab_blackboard, smart_router, web_relay_client


def _arm_board(tmp_path: Path, session_key: str = "sess-exp") -> Path:
    collab_dir = tmp_path / "collab"
    collab_blackboard.update_blackboard(
        session_key,
        {
            "goal_summary": "Harden expansion review",
            "debate_agreed_contract": [{"name": "session_isolation"}],
            "modified_files": ["src/frostbyte/smart_router.py"],
            "expansion_due": True,
            "expansion_state": "armed",
        },
        base_dir=collab_dir,
    )
    return collab_dir


def test_expansion_uses_stable_session_id_and_strips_json_fences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collab_dir = _arm_board(tmp_path, "sess-iso")
    monkeypatch.setenv("FROSTBYTE_EXPANSION_ENABLED", "1")
    seen_calls: list[dict[str, object]] = []

    def _fake_stream(**kwargs: object) -> dict[str, object]:
        seen_calls.append(dict(kwargs))
        payload = {
            "proposals": [
                {
                    "title": "Add regression test",
                    "why": "Verify fence stripping.",
                    "files": ["tests/test_expansion_job.py"],
                }
            ],
            "nothing_above_value": False,
        }
        return {
            "ok": True,
            "summary": {"text": f"```json\n{json.dumps(payload)}\n```"},
        }

    monkeypatch.setattr(web_relay_client, "stream_gemini_turn", _fake_stream)
    res = smart_router._run_expansion_job("sess-iso", collab_dir, "ws_debate_relay", tmp_path / "relay")
    assert res["ok"] is True
    assert res["proposals"] == 1
    assert len(seen_calls) == 1
    sid = str(seen_calls[0].get("session_id") or "")
    # Expansion keeps an "exp:"-prefixed session but must NOT mint a fresh id per attempt (new-chat
    # creation per attempt intermittently returns an empty/error body -> raw_len=0). One stable id.
    assert sid.startswith("exp:sess-iso:")
    assert seen_calls[0].get("purpose") == "expansion"


@pytest.mark.parametrize(
    ("raw_reply", "expected_kind"),
    [
        ("", "no_text"),
        ("   \n  ", "no_text"),
        ("Sorry, I cannot process this request right now.", "non_json"),
        ('{"proposals": [{"title": "Cut off mid-stream"', "truncated"),
        ('{"unexpected_key": 123}', "invalid_schema"),
    ],
)
def test_expansion_classifies_parse_errors_and_persists_raw_observability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_reply: str,
    expected_kind: str,
) -> None:
    collab_dir = _arm_board(tmp_path, f"sess-{expected_kind}")
    monkeypatch.setenv("FROSTBYTE_EXPANSION_ENABLED", "1")
    monkeypatch.setenv("FROSTBYTE_EXPANSION_ATTEMPTS", "3")
    monkeypatch.setattr(smart_router.time, "sleep", lambda _s: None)

    seen_sids: list[str] = []

    def _fake_stream(**kwargs: object) -> dict[str, object]:
        seen_sids.append(str(kwargs.get("session_id") or ""))
        return {"ok": True, "summary": {"text": raw_reply}}

    monkeypatch.setattr(web_relay_client, "stream_gemini_turn", _fake_stream)
    res = smart_router._run_expansion_job(
        f"sess-{expected_kind}", collab_dir, "ws_debate_relay", tmp_path / "relay"
    )
    assert res == {"ok": False, "error": f"expansion_{expected_kind}"}
    assert len(seen_sids) == 3
    assert len(set(seen_sids)) == 1  # reuse the SAME established session across attempts (not fresh per attempt)

    board = collab_blackboard.load_blackboard(f"sess-{expected_kind}", base_dir=collab_dir)
    assert board.get("expansion_last_error") == expected_kind
    assert board.get("expansion_parse_error_kind") == expected_kind
    assert board.get("expansion_raw_head") == raw_reply[:240]
    assert board.get("expansion_raw_len") == len(raw_reply)
    assert board.get("expansion_session_id") == seen_sids[-1]
    assert expected_kind in str(board.get("expansion_report") or "")
