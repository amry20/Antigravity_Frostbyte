from __future__ import annotations

import json
from pathlib import Path

import pytest

from frostbyte import collab_blackboard, smart_router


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


def test_expansion_native_reviewer_and_strips_json_fences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collab_dir = _arm_board(tmp_path, "sess-iso")
    monkeypatch.setenv("FROSTBYTE_EXPANSION_ENABLED", "1")
    seen_calls: list[dict[str, object]] = []

    def _fake_reviewer(prompt: str, **kwargs: object) -> tuple[str, str, str]:
        seen_calls.append({"prompt": prompt, **kwargs})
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
        return f"```json\n{json.dumps(payload)}\n```", "gemini-3-flash", ""

    monkeypatch.setattr(smart_router, "_call_native_reviewer", _fake_reviewer)
    res = smart_router._run_expansion_job("sess-iso", collab_dir)
    assert res["ok"] is True
    assert res["proposals"] == 1
    assert len(seen_calls) == 1
    assert seen_calls[0].get("json_reply") is True
    assert "EXPANSION REVIEW" in str(seen_calls[0]["prompt"])


@pytest.mark.parametrize(
    "raw_reply",
    [
        "",
        "   \n  ",
        "Sorry, I cannot process this request right now.",
        '{"proposals": [{"title": "Cut off mid-stream"',
        '{"unexpected_key": 123}',
    ],
)
def test_expansion_unparseable_reply_is_inconclusive_with_observability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_reply: str,
) -> None:
    collab_dir = _arm_board(tmp_path, "sess-bad")
    monkeypatch.setenv("FROSTBYTE_EXPANSION_ENABLED", "1")
    monkeypatch.setenv("FROSTBYTE_EXPANSION_ATTEMPTS", "3")
    monkeypatch.setattr(smart_router.time, "sleep", lambda _s: None)

    calls: list[str] = []

    def _fake_reviewer(prompt: str, **kwargs: object) -> tuple[str, str, str]:
        calls.append(prompt)
        return raw_reply, "gemini-3-flash", ""

    monkeypatch.setattr(smart_router, "_call_native_reviewer", _fake_reviewer)
    res = smart_router._run_expansion_job("sess-bad", collab_dir)
    # Empty/unparseable on every attempt is INCONCLUSIVE, never "no value".
    assert res == {"ok": False, "error": "expansion:no_text"}
    assert len(calls) == 3

    board = collab_blackboard.load_blackboard("sess-bad", base_dir=collab_dir)
    assert board.get("expansion_last_error") == "no_text"
    assert board.get("expansion_raw_head") == raw_reply[:240]
    assert board.get("expansion_raw_len") == len(raw_reply)
    assert "INCONCLUSIVE" in str(board.get("expansion_report") or "")


def test_expansion_reviewer_error_kind_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collab_dir = _arm_board(tmp_path, "sess-err")
    monkeypatch.setenv("FROSTBYTE_EXPANSION_ENABLED", "1")
    monkeypatch.setenv("FROSTBYTE_EXPANSION_ATTEMPTS", "1")
    monkeypatch.setattr(
        smart_router,
        "_call_native_reviewer",
        lambda prompt, **kw: ("", "gemini-3-flash", "http_503"),
    )
    res = smart_router._run_expansion_job("sess-err", collab_dir)
    assert res == {"ok": False, "error": "expansion:http_503"}
    board = collab_blackboard.load_blackboard("sess-err", base_dir=collab_dir)
    assert board.get("expansion_last_error") == "http_503"


def test_expansion_job_records_only_before_main_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collab_dir = _arm_board(tmp_path, "sess-rec")
    monkeypatch.setenv("FROSTBYTE_EXPANSION_ENABLED", "1")
    monkeypatch.delenv("FROSTBYTE_EXPANSION_MODE", raising=False)
    payload = {
        "proposals": [
            {
                "title": "Add test coverage",
                "why": "Keep expansion deterministic.",
                "files": ["tests/test_expansion_job.py"],
                "impact": "high",
                "confidence": "high",
                "test_cost": "low",
                "evidence": "tests/test_expansion_job.py:1",
            }
        ],
        "nothing_above_value": False,
    }
    monkeypatch.setattr(
        smart_router,
        "_call_native_reviewer",
        lambda prompt, **kw: (json.dumps(payload), "gemini-3-flash", ""),
    )
    res = smart_router._run_expansion_job("sess-rec", collab_dir)
    assert res["ok"] is True
    assert res["active"] is False
    board = collab_blackboard.load_blackboard("sess-rec", base_dir=collab_dir)
    notes = " ".join(str(n.get("text") or "") for n in (board.get("advisory_notes") or []))
    assert "[FrostByte Expansion - recorded]" in notes
    assert "Implement this adjacent improvement now" not in notes
