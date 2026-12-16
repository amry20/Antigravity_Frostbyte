"""Regression tests: persistent Gemini Web canned errors must rotate the relay conversation.

Live evidence (uji 10 + store audit): tasks across different models/efforts/prompt
lengths on the SAME persistent relay intermittently answer with Gemini Web's canned
failure text ("I encountered an error doing what you asked. Could you try again?"
and wording variants). The old ladder retried on the poisoned conversation and then
FAILED, so every later job on that relay kept hitting the wall (consult deadlock).
Fix: broaden canned detection and escalate a persistent canned error to the existing
handover rotation (rotate_relay_session + fresh chat), once per turn.
"""

from __future__ import annotations

from typing import Any

import pytest

from frostbyte import web_relay_client, web_relay_store

CANNED1 = "I encountered an error doing what you asked. Could you try again?"
CANNED2 = "I seem to be encountering an error. Can I try something else for you?"


class TestCannedDetection:
    @pytest.mark.parametrize(
        "text",
        [
            CANNED1,
            CANNED2,
            "I'm offline right now. Start a new chat and try again.",
            "Sorry, something didn't work as expected. Try again.",
            "Sorry, something did not work as expected. Try again.",
            "Temporarily unavailable. Try again later.",
            "Saya mengalami kesalahan saat melakukan apa yang Anda minta. Bisakah mencoba lagi?",
            "Maaf, terjadi kesalahan. Silakan coba lagi.",
            "I’M HAVING A HARD TIME FULFILLING YOUR REQUEST.  Can I help with something else?",
        ],
    )
    def test_variants_detected(self, text: str) -> None:
        assert web_relay_client.is_canned_gemini_error_text(text), text

    @pytest.mark.parametrize(
        "text",
        [
            "LGTM: code is read-only and safe.",
            "I am encountering an error in this code, specifically the KeyError at line 42 in parser.py.",
            "The function returns an error when the file is missing; consider guarding with exists().",
            "ON_TRACK: tests pass, moving to wiring.",
            "",
            "Sorry, something didn't work as expected — but here is the full analysis of your module: "
            + ("long substantive continuation " * 20),
        ],
    )
    def test_no_false_positives(self, text: str) -> None:
        assert not web_relay_client.is_canned_gemini_error_text(text), text


def _seed(tmp_path, model_cat: str):  # noqa: ANN001, ANN202
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "123",
            "snlm0e": "at_1",
            "gql_sub_unavailable": True,
            "available_models": [
                {"id": "8c46e95b1a07cecc", "name": "Auto", "mode_category": "MODE_CATEGORY_AUTO", "mode_category_num": 4, "is_default": True},
                {"id": "1111222233334444", "name": "Flash", "mode_category": "MODE_CATEGORY_FAST", "mode_category_num": 1},
            ],
        },
        base_dir=tmp_path,
    )


def _fake_transport(script: list[str], seen: list[dict]) -> Any:
    """Return a fake _stream_generate_http_callback: script entries starting with
    'CANNED' emit canned error text, others emit the entry itself."""

    def _fake(**kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        seen.append(dict(kwargs))
        step = script[len(seen) - 1] if len(seen) <= len(script) else script[-1]
        txt = CANNED1 if step == "CANNED" else step
        return ("200", "ok", [{"text": txt}], False, "", False)

    return _fake


def _fake_summarize(mode_cat: str, seen: list[dict]) -> Any:
    def _fake(items: list[dict[str, Any]]) -> dict[str, Any]:
        txt = str(items[0]["text"])
        n = len(seen)
        return {
            "conversationId": f"c_step{n}",
            "requestId": f"r{n}",
            "responseId": f"resp{n}",
            "phases": ["COMPLETED"],
            "thoughts": [],
            "status_updates": [],
            "text": txt,
            "display_text": txt,
            "interactive_prompts": [],
            "errors": [],
            "modelAttributionName": mode_cat,
            "resolvedModeCategory": mode_cat,
        }

    return _fake


def test_explicit_mode_persistent_canned_rotates_relay_once(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # In-turn "Redo" retries are covered in test_stream_generate_protocol.py;
    # this test pins the fallback chain that runs once retries are exhausted.
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "1")
    _seed(tmp_path, "MODE_CATEGORY_FAST")
    web_relay_store.save_relay(
        "ws_rot",
        {"conversation_id": "c_poison", "parent_request_id": "r_p", "parent_response_id": "rp_p"},
        base_dir=tmp_path,
    )
    seen: list[dict] = []
    rotations: list[dict] = []

    _orig_rotate = web_relay_store.rotate_relay_session

    def _spy_rotate(relay_id, base_dir=None, *, summary="", reason="", account_id=None, **kw):  # noqa: ANN001, ANN002, ANN003
        rotations.append({"relay_id": relay_id, "reason": reason})
        return _orig_rotate(
            relay_id, summary=summary, reason=reason, base_dir=base_dir, account_id=account_id, **kw
        )

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_transport(["CANNED", "CANNED", "Healthy answer"], seen))
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize("MODE_CATEGORY_FAST", seen))
    monkeypatch.setattr(web_relay_client.web_relay_store, "rotate_relay_session", _spy_rotate)

    res = web_relay_client.stream_gemini_turn(
        prompt="consult: what is wrong",
        model="fast",
        relay_id="ws_rot",
        conversation_id="c_poison",
        parent_request_id="r_p",
        parent_response_id="rp_p",
        base_dir=tmp_path,
    )
    assert res["ok"] is True, res
    assert res["summary"]["display_text"] == "Healthy answer"
    assert len(seen) == 3, "original -> auto same-chat -> rotated fresh chat"
    assert len(rotations) == 1 and rotations[0]["reason"] == "canned_gemini_error"
    assert "c_poison" in str(seen[0].get("body") or "")
    assert "c_poison" not in str(seen[2].get("body") or ""), "post-rotation retry must start a fresh chat"


def test_auto_mode_blind_chat_canned_falls_through_to_rotation(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "1")
    _seed(tmp_path, "MODE_CATEGORY_AUTO")
    web_relay_store.save_relay(
        "ws_rot2",
        {"conversation_id": "c_poison2", "parent_request_id": "r_p2", "parent_response_id": "rp_p2"},
        base_dir=tmp_path,
    )
    seen: list[dict] = []
    rotations: list[dict] = []

    _orig_rotate = web_relay_store.rotate_relay_session

    def _spy_rotate(relay_id, base_dir=None, *, summary="", reason="", account_id=None, **kw):  # noqa: ANN001, ANN002, ANN003
        rotations.append({"relay_id": relay_id, "reason": reason})
        return _orig_rotate(
            relay_id, summary=summary, reason=reason, base_dir=base_dir, account_id=account_id, **kw
        )

    # 1: original canned -> 2: blind fresh chat canned -> 3: handover-rotated fresh chat OK
    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_transport(["CANNED", "CANNED", "Rotated with summary"], seen))
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize("MODE_CATEGORY_AUTO", seen))
    monkeypatch.setattr(web_relay_client.web_relay_store, "rotate_relay_session", _spy_rotate)

    res = web_relay_client.stream_gemini_turn(
        prompt="plan review",
        model="auto",
        relay_id="ws_rot2",
        conversation_id="c_poison2",
        parent_request_id="r_p2",
        parent_response_id="rp_p2",
        base_dir=tmp_path,
    )
    assert res["ok"] is True, res
    assert res["summary"]["display_text"] == "Rotated with summary"
    assert len(rotations) == 1 and rotations[0]["relay_id"] == "ws_rot2"


def test_rotation_retry_canned_stops_without_loop(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(tmp_path, "MODE_CATEGORY_FAST")
    web_relay_store.save_relay(
        "ws_rot3",
        {"conversation_id": "c_poison3", "parent_request_id": "r_p3", "parent_response_id": "rp_p3"},
        base_dir=tmp_path,
    )
    seen: list[dict] = []
    rotations: list[dict] = []

    _orig_rotate = web_relay_store.rotate_relay_session

    def _spy_rotate(relay_id, base_dir=None, *, summary="", reason="", account_id=None, **kw):  # noqa: ANN001, ANN002, ANN003
        rotations.append({"relay_id": relay_id, "reason": reason})
        return _orig_rotate(
            relay_id, summary=summary, reason=reason, base_dir=base_dir, account_id=account_id, **kw
        )

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_transport(["CANNED"], seen))
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize("MODE_CATEGORY_FAST", seen))
    monkeypatch.setattr(web_relay_client.web_relay_store, "rotate_relay_session", _spy_rotate)

    res = web_relay_client.stream_gemini_turn(
        prompt="still broken",
        model="fast",
        relay_id="ws_rot3",
        conversation_id="c_poison3",
        parent_request_id="r_p3",
        parent_response_id="rp_p3",
        base_dir=tmp_path,
    )
    assert res["ok"] is False
    assert len(rotations) == 1, "must not rotate more than once per turn"
