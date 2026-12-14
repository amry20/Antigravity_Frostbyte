import json
import threading
from pathlib import Path
from typing import Any

import pytest

from frostbyte import mcp_server, web_relay_cards, web_relay_client, web_relay_store
from frostbyte.config import Config


def test_web_relay_store_roundtrip_and_validation(tmp_path: Path) -> None:
    web_relay_store.save_cookie("SID=abc; SAPISID=xyz", base_dir=tmp_path)
    assert web_relay_store.load_cookie(base_dir=tmp_path) == "SID=abc; SAPISID=xyz"

    st = web_relay_store.update_state({"logged_in": True, "bl": "boq_1"}, base_dir=tmp_path)
    assert st["logged_in"] is True
    assert web_relay_store.load_state(base_dir=tmp_path)["bl"] == "boq_1"

    web_relay_store.save_relay(
        "design-thread",
        {"conversation_id": "c_1", "parent_request_id": "r_1", "parent_response_id": "resp_1"},
        base_dir=tmp_path,
    )
    assert web_relay_store.load_relay("design-thread", base_dir=tmp_path)["conversation_id"] == "c_1"

    task = web_relay_store.create_task(prompt="hello", relay_id="design-thread", base_dir=tmp_path)
    assert task["status"] == "running"
    updated = web_relay_store.update_task(task["task_id"], {"status": "completed", "text": "world"}, base_dir=tmp_path)
    assert updated is not None and updated["text"] == "world"

    with pytest.raises(ValueError):
        web_relay_store.load_task("../bad", base_dir=tmp_path)
    with pytest.raises(ValueError):
        web_relay_store.load_relay("../bad", base_dir=tmp_path)


def test_web_relay_store_concurrent_state_updates(tmp_path: Path) -> None:
    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            for j in range(5):
                web_relay_store.update_state({f"k_{idx}_{j}": idx * 10 + j}, base_dir=tmp_path)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    final = web_relay_store.load_state(base_dir=tmp_path)
    assert len(final) == 20


def test_parse_cookie_input_variants() -> None:
    curl_str = "curl 'https://gemini.google.com/app' -H 'cookie: __Secure-1PSID=aaa; SAPISID=bbb'"
    assert web_relay_client.parse_cookie_input(curl_str) == "__Secure-1PSID=aaa; SAPISID=bbb"

    ps_str = '$session.Cookies.Add((New-Object System.Net.Cookie("__Secure-1PSID", "p1", "/", ".google.com")))'
    assert web_relay_client.parse_cookie_input(ps_str) == "__Secure-1PSID=p1"

    tsv_str = "SAPISID\ts1\t.google.com\t/\nSID\ts2\t.google.com\t/"
    assert web_relay_client.parse_cookie_input(tsv_str) == "SAPISID=s1; SID=s2"

    health = web_relay_client.check_cookie_health(
        web_relay_client.cookie_to_dict("__Secure-1PSID=a; __Secure-3PSID=b; __Secure-1PSIDTS=c; __Secure-1PSIDCC=d; SAPISID=e")
    )
    assert health["core_ok"] is True
    assert health["signing_ok"] is True

    with pytest.raises(ValueError):
        web_relay_client.parse_cookie_input("https://gemini.google.com/app")


def test_cards_151_154_and_xml_elicitations() -> None:
    xml_text = (
        "Intro\n"
        '<ElicitationsGroup><Elicitation question="Pick mode" options=\'["Fast", "Pro"]\'/></ElicitationsGroup>\n'
        "<FollowUp>Next step</FollowUp>"
    )
    disp, xml_prompts = web_relay_cards.extract_prompts_from_text(xml_text)
    assert disp == "Intro"
    assert xml_prompts[0]["kind"] == "elicitations"
    assert xml_prompts[1]["kind"] == "follow_up"

    container = {
        "nested": [
            "https://googleusercontent.com/action_card_content/abc_123",
            {
                "151": [[["Scope?", "Scope", [["Full", "full"], ["Minimal", "min"]]]]],
                "154": [
                    "Run deploy",
                    "Deploy staging?",
                    "Affects staging",
                    [["Confirm", ["x", "confirm_token"]]],
                    [["Cancel", ["y", "cancel_token"]]],
                    None,
                    "Verify logs",
                    None,
                    None,
                    None,
                    None,
                    [["Env", "staging"]],
                ],
            },
        ]
    }
    cards = web_relay_cards.extract_prompts_from_card_container(container)
    assert [c["kind"] for c in cards] == ["questionnaire", "action_card"]
    assert cards[0]["questions"][0]["options"][1]["value"] == "min"
    assert cards[1]["card_url"] == "https://googleusercontent.com/action_card_content/abc_123"
    assert cards[1]["options"][0]["value"] == "confirm_token"

    hydrated = web_relay_cards.hydrate_interactive_summary(
        {"conversationId": "c1", "requestId": "r1", "text": "Are you sure you want to proceed?"},
        fetch_turns_fn=lambda _cid, _lim: [
            {
                "conversationId": "c1",
                "requestId": "r1",
                "responseId": "resp1",
                "assistant_text": "Are you sure you want to proceed?",
                "thoughts": ["checking"],
                "interactive_prompts": [cards[1]],
            }
        ],
    )
    assert hydrated["responseId"] == "resp1"
    assert web_relay_cards.has_blocking_prompt(hydrated["interactive_prompts"])


def test_graphql_stream_parser_and_turn_xsrf_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "rpc_prefix": "/_/BardChatUi",
            "graphql_xsrf": "stale_token",
            "available_models": [{"id": "m_pro", "name": "Pro", "mode_category": "MODE_CATEGORY_PRO"}],
        },
        base_dir=tmp_path,
    )

    calls: list[list[str]] = []

    def _fake_stream(
        *,
        url: str,
        headers: list[str],
        body: str,
        timeout: int,
        on_frame: Any = None,
        cancel_event: Any = None,
    ) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        calls.append(headers)
        if len(calls) == 1:
            err_item = {"error": {"code": 400, "message": "XsrfException: expired"}}
            return "400", json.dumps([err_item]), [err_item], False, "", False
        ok_item = {
            "data": {
                "generate": {
                    "phase": "COMPLETED",
                    "conversationId": "c_new",
                    "requestId": "r_new",
                    "turn": {
                        "response": {
                            "selectedResponseId": "resp_new",
                            "modelResponses": [
                                {
                                    "responseId": "resp_new",
                                    "markdownResponse": "Hello from Gemini",
                                    "thinkingState": [{"thoughtHeader": "Thinking step"}],
                                }
                            ],
                        }
                    },
                }
            }
        }
        if on_frame:
            on_frame(web_relay_client.extract_frame_snapshot(ok_item), ok_item)
        return "200", json.dumps([ok_item]), [ok_item], False, "", False

    monkeypatch.setattr(web_relay_client, "_stream_http_raw_callback", _fake_stream)
    monkeypatch.setattr(
        web_relay_client,
        "fetch_graphql_xsrf",
        lambda cookie_str, rpc_prefix="/_/BardChatUi", timeout=20: ("200", "fresh_token"),
    )

    res = web_relay_client.stream_gemini_turn(
        prompt="hi",
        model="pro",
        effort="high",
        relay_id="main",
        base_dir=tmp_path,
    )
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["summary"]["display_text"] == "Hello from Gemini"
    assert res["summary"]["thoughts"] == ["Thinking step"]
    assert len(calls) == 2
    assert "X-Framework-XSRF-Token: fresh_token" in calls[1]
    assert web_relay_store.load_relay("main", base_dir=tmp_path)["conversation_id"] == "c_new"


def test_mcp_web_relay_tools_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROSTBYTE_WEB_RELAY_DIR", str(tmp_path))
    cfg = Config(data_dir=tmp_path)

    listed = mcp_server.handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, cfg)
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert {"fb_web_login", "fb_web_models", "fb_web_chat", "fb_web_status", "fb_web_reply"} <= tool_names

    login_resp = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "fb_web_login",
                "arguments": {"cookie": "__Secure-1PSID=abc; SAPISID=xyz", "verify": False},
            },
        },
        cfg,
    )
    login_data = json.loads(login_resp["result"]["content"][0]["text"])
    assert login_data["cookie_saved"] is True
    assert "abc" not in login_resp["result"]["content"][0]["text"]

    web_relay_store.save_state(
        {
            "logged_in": True,
            "available_models": [{"id": "m1", "name": "4 Neon", "mode_category": "MODE_CATEGORY_PRO"}],
        }
    )
    models_resp = mcp_server.handle_mcp_request(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fb_web_models", "arguments": {}}},
        cfg,
    )
    models_data = json.loads(models_resp["result"]["content"][0]["text"])
    assert models_data["recommended"]["model"] == "4-neon"

    def _fake_stream_turn(**kwargs: Any) -> dict[str, Any]:
        prompts = [
            {
                "kind": "questionnaire",
                "source": "card_151",
                "questions": [{"question": "Target env?", "header": "Env", "options": []}],
            }
        ]
        if "Target env?" in kwargs["prompt"]:
            return {
                "ok": True,
                "status": "completed",
                "http_status": "200",
                "timed_out": False,
                "cancelled": False,
                "elapsed": 0.1,
                "stderr": "",
                "turn_id": "t2",
                "meta": {"mode_cat_enum": "MODE_CATEGORY_PRO"},
                "summary": {
                    "conversationId": "c_mcp",
                    "requestId": "r_2",
                    "responseId": "resp_2",
                    "phases": ["COMPLETED"],
                    "thoughts": [],
                    "status_updates": [],
                    "text": "Done for prod",
                    "display_text": "Done for prod",
                    "interactive_prompts": [],
                    "errors": [],
                    "modelAttributionName": "Pro",
                },
            }
        return {
            "ok": True,
            "status": "requires_input",
            "http_status": "200",
            "timed_out": False,
            "cancelled": False,
            "elapsed": 0.1,
            "stderr": "",
            "turn_id": "t1",
            "meta": {"mode_cat_enum": "MODE_CATEGORY_PRO"},
            "summary": {
                "conversationId": "c_mcp",
                "requestId": "r_1",
                "responseId": "resp_1",
                "phases": ["REQUIRES_CLIENT_ACTION"],
                "thoughts": [],
                "status_updates": [],
                "text": "Need details",
                "display_text": "Need details",
                "interactive_prompts": prompts,
                "errors": [],
                "modelAttributionName": "Pro",
            },
        }

    monkeypatch.setattr(web_relay_client, "stream_gemini_turn", _fake_stream_turn)

    chat_resp = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "fb_web_chat", "arguments": {"prompt": "Deploy", "relay_id": "r_slot"}},
        },
        cfg,
    )
    chat_data = json.loads(chat_resp["result"]["content"][0]["text"])
    assert chat_data["status"] == "requires_input"

    status_resp = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "fb_web_status", "arguments": {"task_id": chat_data["task_id"]}},
        },
        cfg,
    )
    assert json.loads(status_resp["result"]["content"][0]["text"])["task_id"] == chat_data["task_id"]

    reply_resp = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "fb_web_reply",
                "arguments": {"task_id": chat_data["task_id"], "answers": ["prod"]},
            },
        },
        cfg,
    )
    reply_data = json.loads(reply_resp["result"]["content"][0]["text"])
    assert reply_data["status"] == "completed"
    assert reply_data["display_text"] == "Done for prod"


def test_fetch_available_models_parses_nested_otaq7b_payload(monkeypatch: Any) -> None:
    nested_payload = [None] * 16
    nested_payload[15] = [
        ["8c46e95b1a07cecc", "Auto", "Adapts to your needs", [2, 140], 2, None, [], False, "", 1, "Auto", "Auto", "Adapts to your needs", None, None, False, "", 6, [], "Auto"],
        ["56fdd199312815e2", "4 Hydrogen", "4 Hydrogen", [2, 140], 2, None, [], False, "", 20, "4 Hydrogen", "Everyday help", "4 Hydrogen", None, None, False, "", 1, [], "4 Hydrogen"],
        ["e6fa609c3fa255c0", "Neon", "4 Neon", [2, 140], 2, None, [], True, "Neon4p0", 4, "Neon", "Deeper analysis", "4 Neon", None, None, True, "Neon4p0", 3, [], "4 Neon"],
    ]

    def _fake_batch(**kwargs: Any) -> tuple[str, list[Any]]:
        return "200", [["wrb.fr", "otAQ7b", json.dumps(nested_payload)]]

    monkeypatch.setattr(web_relay_client, "call_batchexecute", _fake_batch)
    models = web_relay_client.fetch_available_models(cookie_str="__Secure-1PSID=ok")
    assert [m["id"] for m in models] == ["8c46e95b1a07cecc", "56fdd199312815e2", "e6fa609c3fa255c0"]
    assert [m["label"] for m in models] == ["Auto", "4 Hydrogen", "4 Neon"]
    assert models[0]["mode_category"] == "MODE_CATEGORY_AUTO"
    assert models[0]["is_default"] is True
    assert models[1]["mode_category"] == "MODE_CATEGORY_FAST"
    assert models[2]["mode_category"] == "MODE_CATEGORY_PRO"
    best_model, best_effort = web_relay_client.pick_best_account_model({"available_models": models})
    assert best_model == "4-neon"
    assert best_effort == "max"


def test_stream_generate_parser_and_404_fallback(tmp_path: Path, monkeypatch: Any) -> None:
    web_relay_store.save_cookie("__Secure-1PSID=ok; SAPISID=xyz", base_dir=tmp_path)
    web_relay_store.update_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "sid_1",
            "snlm0e": "at_1",
            "account_locale": "en",
            "rpc_prefix": "/_/BardChatUi",
            "graphql_xsrf": "xsrf_1",
            "available_models": [
                {"id": "56fdd199312815e2", "name": "4 Hydrogen", "mode_category": "MODE_CATEGORY_FAST"},
                {"id": "e6fa609c3fa255c0", "name": "Neon", "label": "4 Neon", "mode_category": "MODE_CATEGORY_PRO"},
            ],
        },
        base_dir=tmp_path,
    )

    inner_chunk1 = json.dumps(
        [
            None,
            ["c_sg1", "r_sg1"],
            None,
            None,
            [["rc_sg1", ["Partial"], None, None, None, None, None, None, None, None] + [None] * 27 + [[["**Step 1**\n\nChecked inputs", ["Step 1", "Checked inputs"]]]]],
        ]
    )
    inner_chunk2 = json.dumps(
        [
            None,
            ["c_sg1", "r_sg1"],
            None,
            None,
            [["rc_sg1", ["Final answer"]]],
        ]
    )
    raw_sg_stream = (
        ")]}'\n\n"
        + f"100\n{json.dumps([['wrb.fr', None, inner_chunk1]])}\n"
        + f"100\n{json.dumps([['wrb.fr', None, inner_chunk2]])}\n"
        + '25\n[["e",4,null,null,131]]\n'
        + "__FB_HTTP_STATUS__:200"
    )
    parser = web_relay_client.StreamGenerateStreamParser()
    parsed_frames = parser.push(raw_sg_stream[:80]) + parser.push(raw_sg_stream[80:]) + parser.finish()
    snap = web_relay_client.summarize_graphql_items(parsed_frames)
    assert snap["conversationId"] == "c_sg1"
    assert snap["requestId"] == "r_sg1"
    assert snap["responseId"] == "rc_sg1"
    assert snap["text"] == "Final answer"
    assert snap["thoughts"] == ["**Step 1**\n\nChecked inputs"]
    assert snap["phases"] == ["STREAMING", "COMPLETED"]

    gql_calls: list[str] = []
    sg_calls: list[tuple[str, list[str], str]] = []

    def _fake_gql_404(*, url: str, **kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        gql_calls.append(url)
        return "404", "<html>404</html>", [], False, "", False

    def _fake_sg(*, url: str, headers: list[str], body: str, **kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        sg_calls.append((url, headers, body))
        items = web_relay_client.decode_stream_generate_items(raw_sg_stream)
        return "200", raw_sg_stream, items, False, "", False

    monkeypatch.setattr(web_relay_client, "_stream_http_raw_callback", _fake_gql_404)
    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)

    # Turn 1: hits 404 on gql_sub_url, falls back to StreamGenerate, persists gql_sub_unavailable=True
    res1 = web_relay_client.stream_gemini_turn(prompt="hello", model="pro", relay_id="r_sg", base_dir=tmp_path)
    assert res1["ok"] is True
    assert res1["summary"]["display_text"] == "Final answer"
    assert len(gql_calls) == 1
    assert len(sg_calls) == 1
    assert any("X-Goog-Ext-525001261-Jspb: [1,null,null,null,\"e6fa609c3fa255c0\"]" == h for h in sg_calls[0][1])
    assert web_relay_store.load_state(tmp_path)["gql_sub_unavailable"] is True

    # Turn 2: skips gql_sub_url completely and passes [cid, rid, rcid] continuation context
    res2 = web_relay_client.stream_gemini_turn(prompt="follow-up", model="fast", relay_id="r_sg", base_dir=tmp_path)
    assert res2["ok"] is True
    assert len(gql_calls) == 1
    assert len(sg_calls) == 2
    assert "c_sg1" in sg_calls[1][2] and "r_sg1" in sg_calls[1][2] and "rc_sg1" in sg_calls[1][2]
    assert any("X-Goog-Ext-525001261-Jspb: [1,null,null,null,\"56fdd199312815e2\"]" == h for h in sg_calls[1][1])

    # Verify sync_session preserves gql_sub_unavailable=True across restarts/refreshes
    monkeypatch.setattr(
        web_relay_client,
        "run_curl_request",
        lambda *a, **kw: ("200", "https://gemini.google.com/app", '<script>window.WIZ_global_data = {"SNlM0e":"at2","cfb2h":"boq_2","FdrFJe":"456","oPEP7c":"u@x.com"};</script>'),
    )
    monkeypatch.setattr(web_relay_client, "fetch_graphql_xsrf", lambda *a, **kw: ("200", "xsrf2"))
    monkeypatch.setattr(web_relay_client, "fetch_available_models", lambda *a, **kw: [])
    synced = web_relay_client.sync_session(cookie_str="__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    assert synced["gql_sub_unavailable"] is True


def test_stream_generate_parser_captures_wrb_error() -> None:
    raw = ")]}'\n\n39\n" + json.dumps([["wrb.fr", None, None, None, None, [13]]]) + "\n"
    items = web_relay_client.decode_stream_generate_items(raw)
    snap = web_relay_client.summarize_graphql_items(items)
    assert snap["errors"]
    assert snap["errors"][0]["code"] == 13


def test_stream_generate_resets_stale_conversation_on_persistent_rpc_13(tmp_path: Path, monkeypatch: Any) -> None:
    web_relay_store.save_state(
        {
            "logged_in": True,
            "snlm0e": "at1",
            "f_sid": "123",
            "bl": "boq_1",
            "gql_sub_unavailable": True,
        },
        base_dir=tmp_path,
    )
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_relay(
        "r_dead",
        {
            "conversation_id": "c_dead",
            "parent_request_id": "r_old",
            "parent_response_id": "rc_old",
        },
        base_dir=tmp_path,
    )

    err13_raw = ")]}'\n\n39\n" + json.dumps([["wrb.fr", None, None, None, None, [13]]]) + "\n"
    ok_payload = [None, ["c_new", "r_new"], None, None, [["rc_new", ["Recovered answer"], None, None, None, None, None, None, [2]]], None, None, None, "r_new"]
    ok_raw = ")]}'\n\n120\n" + json.dumps([["wrb.fr", None, json.dumps(ok_payload)]]) + "\n"
    calls: list[str] = []

    monkeypatch.setattr(web_relay_client, "sync_session", lambda **kw: {"snlm0e": "at2", "f_sid": "123", "bl": "boq_1"})

    def _fake_sg(*, url: str, headers: list[str], body: str, **kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        calls.append(body)
        if "c_dead" in body:
            return "200", err13_raw, web_relay_client.decode_stream_generate_items(err13_raw), False, "", False
        return "200", ok_raw, web_relay_client.decode_stream_generate_items(ok_raw), False, "", False

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)

    res = web_relay_client.stream_gemini_turn(prompt="hello", model="fast", relay_id="r_dead", base_dir=tmp_path)
    assert res["ok"] is True
    assert res["summary"]["display_text"] == "Recovered answer"
    assert len(calls) == 3
    assert "c_dead" in calls[0] and "c_dead" in calls[1]
    assert "c_dead" not in calls[2]
    saved = web_relay_store.load_relay("r_dead", base_dir=tmp_path)
    assert saved["conversation_id"] == "c_new"


def test_auto_route_audit_log_roundtrip_and_trim(tmp_path: Path) -> None:
    for i in range(15):
        web_relay_store.append_auto_route_log(
            {
                "conversation_id": f"conv-{i}",
                "invocation_num": 0,
                "route": "web_relay" if i % 2 == 0 else "tools",
                "reason": "standalone_qa" if i % 2 == 0 else "tool_keyword",
                "model": "auto",
                "injected": i % 2 == 0,
                "prompt_preview": f"prompt number {i}",
            },
            base_dir=tmp_path,
            max_entries=10,
        )
    logs = web_relay_store.list_auto_route_logs(limit=20, base_dir=tmp_path)
    assert len(logs) == 10
    assert logs[0]["conversation_id"] == "conv-14"
    assert logs[-1]["conversation_id"] == "conv-5"
    web_relay_store.clear_auto_route_logs(base_dir=tmp_path)
    assert web_relay_store.list_auto_route_logs(limit=20, base_dir=tmp_path) == []


def test_hydrate_does_not_leak_previous_turn_on_empty_failure() -> None:
    called = False

    def _fetch(_cid: str, _lim: int) -> list[dict[str, Any]]:
        nonlocal called
        called = True
        return [
            {
                "conversationId": "c_prev",
                "requestId": "r_prev",
                "responseId": "resp_prev",
                "assistant_text": "NEEDS_CONTEXT: old_turn.md",
                "interactive_prompts": [],
            }
        ]

    hydrated = web_relay_cards.hydrate_interactive_summary(
        {"conversationId": "c_prev", "requestId": "", "responseId": "", "text": ""},
        fetch_turns_fn=_fetch,
    )
    assert called is False
    assert hydrated["text"] == ""
    assert hydrated["display_text"] == ""


def test_stream_gemini_turn_marks_curl_error_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "123",
            "snlm0e": "at_1",
            "gql_sub_unavailable": True,
        },
        base_dir=tmp_path,
    )

    def _fake_sg_curl_err(**kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        return (
            "200",
            ")]}'\n",
            [],
            False,
            "curl: (28) Operation timed out after 90001 milliseconds with 44 bytes received",
            False,
        )

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg_curl_err)
    res = web_relay_client.stream_gemini_turn(prompt="hello", model="pro", base_dir=tmp_path)
    assert res["ok"] is False
    assert res["status"] == "failed"


def test_stream_gemini_turn_falls_back_to_auto_on_canned_pro_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
                {"id": "e6fa609c3fa255c0", "name": "Neon", "mode_category": "MODE_CATEGORY_PRO", "mode_category_num": 3},
            ],
        },
        base_dir=tmp_path,
    )

    seen_headers: list[list[str]] = []

    def _fake_sg(*, headers: list[str], **kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        seen_headers.append(headers)
        if len(seen_headers) == 1:
            return ("200", "ok", [{"text": "I'm having a hard time fulfilling your request. Can I help you with something else instead?"}], False, "", False)
        return ("200", "ok", [{"text": "LGTM"}], False, "", False)

    def _fake_summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
        txt = str(items[0]["text"])
        return {
            "conversationId": "c1",
            "requestId": "r1",
            "responseId": "rc1",
            "phases": ["COMPLETED"],
            "thoughts": [],
            "status_updates": [],
            "text": txt,
            "display_text": txt,
            "interactive_prompts": [],
            "errors": [],
            "modelAttributionName": "",
            "resolvedModeCategory": "",
        }

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize)
    res = web_relay_client.stream_gemini_turn(prompt="review diff", model="pro", base_dir=tmp_path)
    assert len(seen_headers) == 2
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["summary"]["display_text"] == "LGTM"
    assert res["meta"]["mode_cat_enum"] == "MODE_CATEGORY_AUTO"


def test_background_turns_serialize_per_relay_id_and_chain_latest_coords(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import time

    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {"logged_in": True, "bl": "boq_1", "f_sid": "123", "snlm0e": "at_1", "gql_sub_unavailable": True},
        base_dir=tmp_path,
    )

    entered_1 = threading.Event()
    release_1 = threading.Event()
    seen_bodies: list[str] = []

    def _fake_sg(*, body: str, **kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        idx = len(seen_bodies) + 1
        seen_bodies.append(body)
        if idx == 1:
            entered_1.set()
            assert release_1.wait(timeout=3.0)
            return ("200", "ok1", [{"idx": 1}], False, "", False)
        return ("200", "ok2", [{"idx": 2}], False, "", False)

    def _fake_summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
        idx = int(items[0]["idx"])
        return {
            "conversationId": "c_shared",
            "requestId": f"r_{idx}",
            "responseId": f"rc_{idx}",
            "phases": ["COMPLETED"],
            "thoughts": [],
            "status_updates": [],
            "text": f"ans {idx}",
            "display_text": f"ans {idx}",
            "interactive_prompts": [],
            "errors": [],
            "modelAttributionName": "",
            "resolvedModeCategory": "",
        }

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize)

    t1 = web_relay_client.start_background_turn(prompt="first", model="fast", relay_id="sess__collab", base_dir=tmp_path)
    assert entered_1.wait(timeout=3.0)
    t2 = web_relay_client.start_background_turn(prompt="second", model="fast", relay_id="sess__collab", base_dir=tmp_path)
    time.sleep(0.05)
    assert len(seen_bodies) == 1  # second turn waits on per-relay lock
    release_1.set()

    d1 = web_relay_client.wait_for_task(t1["task_id"], wait_seconds=5.0, base_dir=tmp_path)
    d2 = web_relay_client.wait_for_task(t2["task_id"], wait_seconds=5.0, base_dir=tmp_path)
    assert d1 is not None and d1["status"] == "completed"
    assert d2 is not None and d2["status"] == "completed"
    assert len(seen_bodies) == 2
    assert "c_shared" not in seen_bodies[0]
    assert "c_shared" in seen_bodies[1] and "r_1" in seen_bodies[1] and "rc_1" in seen_bodies[1]
