"""Protocol-level regression tests for the StreamGenerate client.

These pin the behaviour that the reference client (gemini-web-to-api) relies
on: the model selector is built from live discovery data, the request identity
is fresh per attempt while the client generation id is stable, thinking levels
use the web client's numbering, canned replies must match the whole answer, and
a canned answer is retried in-turn like the web UI's "Redo".
"""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from frostbyte import web_relay_client, web_relay_store


def _header_from(headers: list[str]) -> list[Any]:
    for line in headers:
        name, _, value = line.partition(":")
        if name.strip().lower() == "x-goog-ext-525001261-jspb":
            return json.loads(value.strip())
    raise AssertionError("model selector header missing")


def _request_id(headers: list[str]) -> str:
    for line in headers:
        name, _, value = line.partition(":")
        if name.strip().lower() == "x-goog-ext-525005358-jspb":
            return str(json.loads(value.strip())[0])
    raise AssertionError("request id header missing")


def _inner_req(body: str) -> list[Any]:
    fields = urllib.parse.parse_qs(body)
    outer = json.loads(fields["f.req"][0])
    return json.loads(outer[1])


def _summary_from(items: list[dict[str, Any]]) -> dict[str, Any]:
    text = str(items[0]["text"]) if items else ""
    return {
        "conversationId": "c1",
        "requestId": "r1",
        "responseId": "rc1",
        "phases": ["COMPLETED"],
        "thoughts": [],
        "status_updates": [],
        "text": text,
        "display_text": text,
        "interactive_prompts": [],
        "errors": [],
        "modelAttributionName": "",
        "resolvedModeCategory": "",
    }


def test_model_selector_header_carries_discovered_capacity_and_number() -> None:
    twelve = json.loads(
        web_relay_client.build_stream_model_header(
            model_id="abc123",
            capacity_tail=3,
            capacity_field=12,
            model_number=1,
            thinking_flag=2,
            session_id="gen-1",
        )
    )
    assert len(twelve) == 17
    assert twelve[4] == "abc123"
    assert twelve[11] == 3
    assert twelve[14] == 1
    assert twelve[15] == 2
    assert twelve[16] == "GEN-1"

    thirteen = json.loads(
        web_relay_client.build_stream_model_header(
            model_id="def456",
            capacity_tail=2,
            capacity_field=13,
            model_number=3,
            thinking_flag=4,
            session_id="gen-2",
        )
    )
    assert len(thirteen) == 18
    assert thirteen[12] == 2
    assert thirteen[15] == 3
    assert thirteen[16] == 4
    assert thirteen[17] == "GEN-2"


def test_account_capacity_ladder_matches_reference() -> None:
    assert web_relay_client.account_model_capacity([21], []) == (1, 13)
    assert web_relay_client.account_model_capacity([22], []) == (2, 13)
    assert web_relay_client.account_model_capacity([], [115]) == (4, 12)
    assert web_relay_client.account_model_capacity([16], []) == (3, 12)
    assert web_relay_client.account_model_capacity([], [19]) == (2, 12)
    assert web_relay_client.account_model_capacity([], []) == (1, 12)


def test_thinking_flags_follow_web_client_numbering() -> None:
    assert web_relay_client.stream_thinking_flag("low") == 1
    assert web_relay_client.stream_thinking_flag("medium") == 4
    assert web_relay_client.stream_thinking_flag("high") == 2
    assert web_relay_client.stream_thinking_flag("max") == 2
    assert web_relay_client.stream_thinking_flag("") == 1


def test_canned_detection_requires_the_whole_answer() -> None:
    canned = "I'm having a hard time fulfilling your request. Can I help you with something else instead?"
    assert web_relay_client.is_canned_gemini_error_text(canned) is True
    assert web_relay_client.is_canned_gemini_error_text(f"{canned} ") is True
    # A real answer that merely opens with the apology must survive.
    assert web_relay_client.is_canned_gemini_error_text(f"{canned} Here is the analysis you asked for.") is False


def test_default_protocol_is_stream_generate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FROSTBYTE_RELAY_PROTOCOL", raising=False)
    assert web_relay_client._relay_protocol() == "stream_generate"
    monkeypatch.setenv("FROSTBYTE_RELAY_PROTOCOL", "gql")
    assert web_relay_client._relay_protocol() == "gql"


def test_pacing_is_disabled_under_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FROSTBYTE_RELAY_PACING_IN_TESTS", raising=False)
    assert web_relay_client._relay_gap_ms() == (0, 0)
    monkeypatch.setenv("FROSTBYTE_RELAY_PACING_IN_TESTS", "1")
    monkeypatch.delenv("FROSTBYTE_RELAY_MIN_GAP_MS", raising=False)
    monkeypatch.delenv("FROSTBYTE_RELAY_MAX_GAP_MS", raising=False)
    assert web_relay_client._relay_gap_ms() == (1500, 4000)


def test_request_identity_is_fresh_per_turn_but_generation_id_is_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FROSTBYTE_RELAY_PROTOCOL", raising=False)
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f.sid": "sid_1",
            "f_sid": "sid_1",
            "snlm0e": "at_1",
            "account_locale": "en-US",
            "rpc_prefix": "/_/BardChatUi",
            "available_models": [
                {
                    "id": "m_pro",
                    "name": "Pro",
                    "mode_category": "MODE_CATEGORY_PRO",
                    "model_number": 3,
                    "capacity": 2,
                    "capacity_field": 13,
                }
            ],
        },
        base_dir=tmp_path,
    )

    calls: list[tuple[str, list[str], str]] = []

    def _fake_sg(*, url: str, headers: list[str], body: str, **kwargs: Any):
        calls.append((url, headers, body))
        return "200", "ok", [{"text": f"answer {len(calls)}"}], False, "", False

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _summary_from)

    first = web_relay_client.stream_gemini_turn(prompt="one", model="pro", base_dir=tmp_path)
    second = web_relay_client.stream_gemini_turn(prompt="two", model="pro", base_dir=tmp_path)
    assert first["ok"] and second["ok"]

    url1, headers1, body1 = calls[0]
    url2, headers2, body2 = calls[1]
    query1 = urllib.parse.parse_qs(urllib.parse.urlparse(url1).query)
    query2 = urllib.parse.parse_qs(urllib.parse.urlparse(url2).query)
    for query in (query1, query2):
        assert query["at"] == ["at_1"]
        assert query["rt"] == ["c"]
        assert query["hl"] == ["en"]
        assert query["_reqid"][0].isdigit()
    assert query1["_reqid"] != query2["_reqid"]

    header1, header2 = _header_from(headers1), _header_from(headers2)
    assert len(header1) == 18 and len(header2) == 18
    assert header1[12] == 2
    assert header1[15] == 3
    # One client session id for both turns, two distinct per-request ids.
    assert header1[17] == header2[17]
    assert _request_id(headers1) != _request_id(headers2)
    assert _inner_req(body1)[59] != _inner_req(body2)[59]

    referer = [h for h in headers1 if h.lower().startswith("referer:")][0]
    assert referer.endswith("gemini.google.com/")

    state = web_relay_store.load_state(tmp_path)
    assert state["client_generation_id"] == header1[17]


def test_medium_effort_sends_thinking_four(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "sid_1",
            "snlm0e": "at_1",
            "account_locale": "en",
            "rpc_prefix": "/_/BardChatUi",
            "available_models": [{"id": "m_fast", "name": "Fast", "mode_category": "MODE_CATEGORY_FAST"}],
        },
        base_dir=tmp_path,
    )
    seen: list[list[Any]] = []

    def _fake_sg(*, url: str, headers: list[str], body: str, **kwargs: Any):
        seen.append(_header_from(headers))
        return "200", "ok", [{"text": "fine"}], False, "", False

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _summary_from)

    res = web_relay_client.stream_gemini_turn(
        prompt="think", model="fast", effort="medium", base_dir=tmp_path
    )
    assert res["ok"] is True
    assert seen[0][15] == 4


def test_canned_answer_is_retried_in_turn_with_a_new_request_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "3")
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "sid_1",
            "snlm0e": "at_1",
            "account_locale": "en",
            "rpc_prefix": "/_/BardChatUi",
            "available_models": [{"id": "m_auto", "name": "Auto", "mode_category": "MODE_CATEGORY_AUTO"}],
        },
        base_dir=tmp_path,
    )

    requests: list[list[str]] = []

    def _fake_sg(*, url: str, headers: list[str], body: str, **kwargs: Any):
        requests.append(headers)
        if len(requests) == 1:
            return (
                "200",
                "ok",
                [{"text": "I seem to be encountering an error. Can I try something else for you?"}],
                False,
                "",
                False,
            )
        return "200", "ok", [{"text": "Real answer after redo"}], False, "", False

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _summary_from)

    res = web_relay_client.stream_gemini_turn(prompt="hello", model="auto", base_dir=tmp_path)
    assert res["ok"] is True
    assert res["summary"]["display_text"] == "Real answer after redo"
    assert len(requests) == 2
    assert _request_id(requests[0]) != _request_id(requests[1])
    assert not res["summary"].get("errors")


def test_persistent_canned_answer_stops_after_max_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "2")
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "sid_1",
            "snlm0e": "at_1",
            "account_locale": "en",
            "rpc_prefix": "/_/BardChatUi",
            "available_models": [{"id": "m_auto", "name": "Auto", "mode_category": "MODE_CATEGORY_AUTO"}],
        },
        base_dir=tmp_path,
    )
    attempts: list[int] = []

    def _fake_sg(*, url: str, headers: list[str], body: str, **kwargs: Any):
        attempts.append(1)
        return (
            "200",
            "ok",
            [{"text": "Something went wrong. Please try again."}],
            False,
            "",
            False,
        )

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _summary_from)

    res = web_relay_client.stream_gemini_turn(
        prompt="hello", model="auto", base_dir=tmp_path, _allow_canned_fallback=False
    )
    assert res["ok"] is False
    assert len(attempts) == 2
    assert res["summary"]["errors"]


def test_stalled_stream_without_answer_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "2")
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "sid_1",
            "snlm0e": "at_1",
            "account_locale": "en",
            "rpc_prefix": "/_/BardChatUi",
            "available_models": [{"id": "m_auto", "name": "Auto", "mode_category": "MODE_CATEGORY_AUTO"}],
        },
        base_dir=tmp_path,
    )
    calls: list[int] = []

    def _fake_sg(*, url: str, headers: list[str], body: str, **kwargs: Any):
        calls.append(1)
        if len(calls) == 1:
            # Gemini Web kept the connection open and never answered.
            return "", "", [], True, "", False
        return "200", "ok", [{"text": "Recovered from stall"}], False, "", False

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _summary_from)

    res = web_relay_client.stream_gemini_turn(prompt="hello", model="auto", base_dir=tmp_path)
    assert res["ok"] is True
    assert res["summary"]["display_text"] == "Recovered from stall"
    assert len(calls) == 2


def test_auth_headers_build_sapisidhash() -> None:
    import hashlib
    import re as _re
    import time as _time

    headers = web_relay_client._auth_headers(
        "__Secure-1PSID=x; SAPISID=abc123", authuser="0", origin="https://gemini.google.com"
    )
    assert len(headers) == 1
    assert headers[0].startswith("Authorization: SAPISIDHASH ")
    token = headers[0].split(" ", 2)[2]
    ts, _, digest = token.partition("_")
    assert _re.fullmatch(r"\d{10}", ts)
    expected = hashlib.sha1(f"{ts} abc123 https://gemini.google.com".encode("utf-8")).hexdigest()
    assert digest == expected
    assert _time.time() - int(ts) < 60

    # Secondary login slot adds X-Goog-AuthUser; the default slot does not.
    slot2 = web_relay_client._auth_headers("SAPISID=abc123", authuser="2", origin="https://gemini.google.com")
    assert any(h == "X-Goog-AuthUser: 2" for h in slot2)
    assert any(h.startswith("Authorization: SAPISIDHASH") for h in slot2)


def test_stream_generate_request_sends_authorization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=deadbeefcafe", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "sid_1",
            "snlm0e": "at_1",
            "authuser": "0",
            "account_locale": "en",
            "rpc_prefix": "/_/BardChatUi",
            "available_models": [{"id": "m_auto", "name": "Auto", "mode_category": "MODE_CATEGORY_AUTO"}],
        },
        base_dir=tmp_path,
    )
    seen: list[list[str]] = []

    def _fake_sg(*, url: str, headers: list[str], body: str, **kwargs: Any):
        seen.append(headers)
        return "200", "ok", [{"text": "authorized answer"}], False, "", False

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _summary_from)

    res = web_relay_client.stream_gemini_turn(prompt="hello", model="auto", base_dir=tmp_path)
    assert res["ok"] is True
    auth = [h for h in seen[0] if h.lower().startswith("authorization:")]
    assert auth and auth[0].startswith("Authorization: SAPISIDHASH ")


def test_summarize_keeps_the_longest_frame_text() -> None:
    def _frame(text: str) -> dict[str, Any]:
        return {
            "data": {
                "generate": {
                    "phase": "STREAMING",
                    "conversationId": "c1",
                    "turn": {
                        "response": {
                            "selectedResponseId": "r1",
                            "modelResponses": [{"responseId": "r1", "markdownResponse": text}],
                        }
                    },
                }
            }
        }

    summary = web_relay_client.summarize_graphql_items(
        [_frame("this is the complete and longer answer"), _frame("brief")]
    )
    assert summary["text"] == "this is the complete and longer answer"