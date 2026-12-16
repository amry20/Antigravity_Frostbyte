"""Regression: _relay_preflight must read the PING answer from the result summary.

stream_gemini_turn returns the turn text under res["summary"], not at the top
level. Reading only res.get("text") made every preflight (sidecar and legacy)
fail, degrading the relay and sidelining it from the debate.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from frostbyte import collab_blackboard, debate_engine, web_relay_client


class _Prov:
    relay_id = "ws_pf"
    relay_dir = None

    def __init__(self, d):
        self.relay_id = "ws_pf"
        self.relay_dir = d


def test_relay_preflight_reads_summary_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROSTBYTE_RELAY_TRANSPORT", "sidecar")
    monkeypatch.setattr(web_relay_client, "is_canned_gemini_error_text", lambda t: False)
    monkeypatch.setattr(
        web_relay_client,
        "stream_gemini_turn",
        lambda **k: {"ok": True, "status": "completed", "summary": {"text": "PONG", "display_text": "PONG"}},
    )
    board = collab_blackboard.update_blackboard("pf-ok", {}, base_dir=tmp_path)
    out = debate_engine._relay_preflight("pf-ok", board, {"web_relay": _Prov(tmp_path)}, base_dir=tmp_path)
    assert out.get("debate_preflight") == "ok"
    assert not out.get("debate_relay_degraded")


def test_relay_preflight_fails_on_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROSTBYTE_RELAY_TRANSPORT", "sidecar")
    monkeypatch.setattr(web_relay_client, "is_canned_gemini_error_text", lambda t: False)
    monkeypatch.setattr(
        web_relay_client, "stream_gemini_turn", lambda **k: {"ok": False, "status": "failed", "summary": {}}
    )
    board = collab_blackboard.update_blackboard("pf-bad", {}, base_dir=tmp_path)
    out = debate_engine._relay_preflight("pf-bad", board, {"web_relay": _Prov(tmp_path)}, base_dir=tmp_path)
    assert out.get("debate_preflight") == "failed"
    assert out.get("debate_relay_degraded") is True
