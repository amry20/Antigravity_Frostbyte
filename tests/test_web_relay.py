import json
import re
import threading
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from frostbyte import mcp_server, web_relay_cards, web_relay_cdp, web_relay_client, web_relay_store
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
    # The GraphQL subscription is now the explicit rollback path; StreamGenerate
    # is the default protocol.
    monkeypatch.setenv("FROSTBYTE_RELAY_PROTOCOL", "gql")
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
    # "smart" / "auto" default safely to Auto instead of silently upgrading to 4 Neon; "hydrogen-low" maps to 4 Hydrogen
    assert web_relay_client.resolve_model_spec("smart", None, {"available_models": models})[0] == "MODE_CATEGORY_AUTO"
    assert web_relay_client.resolve_model_spec("auto", None, {"available_models": models})[0] == "MODE_CATEGORY_AUTO"
    assert web_relay_client.resolve_model_spec("hydrogen-low", None, {"available_models": models})[0] == "MODE_CATEGORY_FAST"


def test_stream_generate_parser_and_404_fallback(tmp_path: Path, monkeypatch: Any) -> None:
    # This test covers the old protocol's 404 hand-off, which is now the
    # explicit rollback path only.
    monkeypatch.setenv("FROSTBYTE_RELAY_PROTOCOL", "gql")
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

    def _sg_model_header(headers: list[str]) -> list[Any]:
        prefix = "X-Goog-Ext-525001261-Jspb: "
        hit = next((h[len(prefix):] for h in headers if h.startswith(prefix)), "")
        assert hit, headers
        return json.loads(hit)

    def _sg_inner_req(body: str) -> list[Any]:
        from urllib.parse import parse_qs

        form = parse_qs(body)
        outer = json.loads(form["f.req"][0])
        assert outer[0] is None
        return json.loads(outer[1])

    # Turn 1: hits 404 on gql_sub_url, falls back to StreamGenerate, persists gql_sub_unavailable=True
    res1 = web_relay_client.stream_gemini_turn(
        prompt="hello", model="pro", effort="high", relay_id="r_sg", base_dir=tmp_path
    )
    assert res1["ok"] is True
    assert res1["summary"]["display_text"] == "Final answer"
    assert len(gql_calls) == 1
    assert len(sg_calls) == 1
    hdr1 = _sg_model_header(sg_calls[0][1])
    assert hdr1[4] == "e6fa609c3fa255c0"
    assert hdr1[14] == 3
    assert hdr1[15] == 2  # high effort -> extended thinking flag
    inner1 = _sg_inner_req(sg_calls[0][2])
    assert inner1[79] == 3
    assert inner1[80] == 2
    # The sticky gql_sub_unavailable flag is gone: the rollback path costs one
    # 404 per turn instead of poisoning the account state forever.
    assert not web_relay_store.load_state(tmp_path).get("gql_sub_unavailable")

    # Turn 2: gql is attempted again (explicit rollback), then StreamGenerate
    # carries the [cid, rid, rcid] continuation context.
    res2 = web_relay_client.stream_gemini_turn(prompt="follow-up", model="fast", relay_id="r_sg", base_dir=tmp_path)
    assert res2["ok"] is True
    assert len(gql_calls) == 2
    assert len(sg_calls) == 2
    assert "c_sg1" in sg_calls[1][2] and "r_sg1" in sg_calls[1][2] and "rc_sg1" in sg_calls[1][2]
    hdr2 = _sg_model_header(sg_calls[1][1])
    assert hdr2[4] == "56fdd199312815e2"
    assert hdr2[14] == 1
    assert hdr2[15] == 1

    # sync_session no longer persists the retired flag either.
    monkeypatch.setattr(
        web_relay_client,
        "run_curl_request",
        lambda *a, **kw: ("200", "https://gemini.google.com/app", '<script>window.WIZ_global_data = {"SNlM0e":"at2","cfb2h":"boq_2","FdrFJe":"456","oPEP7c":"u@x.com"};</script>'),
    )
    monkeypatch.setattr(web_relay_client, "fetch_graphql_xsrf", lambda *a, **kw: ("200", "xsrf2"))
    monkeypatch.setattr(web_relay_client, "fetch_available_models", lambda *a, **kw: [])
    synced = web_relay_client.sync_session(cookie_str="__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    assert not synced.get("gql_sub_unavailable")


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


def test_is_canned_gemini_error_ignores_model_attribution_and_unicode_apostrophe() -> None:
    summary = {
        "text": "I\u2019m having a hard time fulfilling your request.   Can I help you with something else instead?",
        "modelAttributionName": "MODE_CATEGORY_PRO",
        "thoughts": ["internal"],
    }
    assert web_relay_client._is_canned_gemini_error(summary)
    assert web_relay_client.is_canned_gemini_error_text(
        "I'm having a hard time fulfilling your request. Can I help you with something else instead?"
    )
    assert not web_relay_client.is_canned_gemini_error_text("Normal explanation about error handling.")


def test_stream_gemini_turn_falls_back_to_auto_on_canned_fast_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # In-turn "Redo" retries are covered separately; here the legacy fallback
    # chain must still run once the answer stays canned.
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "1")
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
    calls: list[int] = []

    def _fake_sg(**kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        calls.append(1)
        if len(calls) == 1:
            return (
                "200",
                "ok",
                [{"text": "I'm having a hard time fulfilling your request. Can I help you with something else instead?"}],
                False,
                "",
                False,
            )
        return ("200", "ok", [{"text": "Recovered after fallback"}], False, "", False)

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
            "modelAttributionName": "MODE_CATEGORY_FAST",
            "resolvedModeCategory": "",
        }

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize)
    res = web_relay_client.stream_gemini_turn(prompt="review diff", model="fast", base_dir=tmp_path)
    assert len(calls) == 2
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["summary"]["display_text"] == "Recovered after fallback"
    assert res["meta"]["mode_cat_enum"] == "MODE_CATEGORY_AUTO"


def test_stream_gemini_turn_falls_back_to_fresh_chat_on_canned_auto_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
            ],
        },
        base_dir=tmp_path,
    )
    calls: list[int] = []

    def _fake_sg(**kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        calls.append(1)
        if len(calls) == 1:
            return (
                "200",
                "ok",
                [{"text": "I seem to be encountering an error. Can I try something else for you?"}],
                False,
                "",
                False,
            )
        return ("200", "ok", [{"text": "Fresh chat answer"}], False, "", False)

    def _fake_summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
        txt = str(items[0]["text"])
        return {
            "conversationId": "c_auto_2" if len(calls) > 1 else "c_auto_1",
            "requestId": "r1",
            "responseId": "rc1",
            "phases": ["COMPLETED"],
            "thoughts": [],
            "status_updates": [],
            "text": txt,
            "display_text": txt,
            "interactive_prompts": [],
            "errors": [],
            "modelAttributionName": "MODE_CATEGORY_AUTO",
            "resolvedModeCategory": "",
        }

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize)
    res = web_relay_client.stream_gemini_turn(prompt="explain", model="auto", base_dir=tmp_path)
    assert len(calls) == 2
    assert res["ok"] is True
    assert res["summary"]["display_text"] == "Fresh chat answer"


def test_stream_gemini_turn_falls_back_to_auto_on_canned_pro_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "1")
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


def test_ensure_web_relay_session_and_keepalive_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from frostbyte import cli, web_relay_cdp

    monkeypatch.setattr(web_relay_cdp, "_LAST_INTERACTIVE_LOGIN_TS", 0.0)
    monkeypatch.setattr(web_relay_cdp, "find_cdp_browser", lambda: ("chrome", Path("C:/fake/chrome.exe")))

    # 1) Valid saved cookie -> fast HTTP sync_session succeeds without launching browser
    web_relay_store.save_cookie("SID=valid", base_dir=tmp_path)
    monkeypatch.setattr(
        web_relay_client,
        "sync_session",
        lambda **kw: {"logged_in": True, "account_email": "u@example.com"},
    )
    called_cdp: list[bool] = []
    monkeypatch.setattr(web_relay_cdp, "start_browser_login", lambda **kw: called_cdp.append(bool(kw.get("headless"))) or {"status": "waiting_login"})
    res_sync = web_relay_cdp.ensure_web_relay_session(interactive_fallback=True, base_dir=tmp_path)
    assert res_sync["logged_in"] is True
    assert res_sync["method"] == "sync_session"
    assert called_cdp == []

    # 2) Expired cookie + persistent profile -> tries silent headless CDP first
    (tmp_path / "browser_profile").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(web_relay_client, "sync_session", lambda **kw: (_ for _ in ()).throw(RuntimeError("expired")))
    hl_calls: list[bool] = []

    def _fake_blocking(**kw: Any) -> dict[str, Any]:
        hl_calls.append(bool(kw.get("headless")))
        return {"status": "logged_in", "account_email": "hl@example.com"}

    monkeypatch.setattr(web_relay_cdp, "login_via_browser_blocking", _fake_blocking)
    res_hl = web_relay_cdp.ensure_web_relay_session(interactive_fallback=True, base_dir=tmp_path)
    assert res_hl["logged_in"] is True
    assert res_hl["method"] == "cdp_headless"
    assert hl_calls == [True]

    # 3) Headless fails -> opens interactive CDP once, then respects cooldown on immediate repeat
    monkeypatch.setattr(web_relay_cdp, "login_via_browser_blocking", lambda **kw: {"status": "error"})
    res_int = web_relay_cdp.ensure_web_relay_session(interactive_fallback=True, base_dir=tmp_path, interactive_cooldown_sec=1800.0)
    assert res_int["method"] == "cdp_interactive"
    assert called_cdp == [False]
    res_cd = web_relay_cdp.ensure_web_relay_session(interactive_fallback=True, base_dir=tmp_path, interactive_cooldown_sec=1800.0)
    assert res_cd["method"] == "interactive_cooldown"
    assert len(called_cdp) == 1

    # 4) Keepalive thread runs initial check and exits cleanly on stop_event
    logs: list[str] = []
    ev = threading.Event()
    monkeypatch.setattr(
        web_relay_cdp,
        "ensure_web_relay_session",
        lambda **kw: (ev.set(), {"logged_in": True, "method": "sync_session", "account_email": "ok@x"})[1],
    )
    th = web_relay_cdp.start_web_relay_keepalive_thread(
        stop_event=ev,
        base_dir=tmp_path,
        auto_cdp_login=True,
        interval_minutes=5.0,
        startup_delay_sec=0.0,
        on_log=logs.append,
    )
    th.join(timeout=3.0)
    assert not th.is_alive()
    assert any("sync_session" in m for m in logs)

    # 5) CLI serve parser supports --auto-cdp-login and --cdp-refresh-minutes
    parsed = cli._build_parser().parse_args(["serve", "--auto-cdp-login", "--cdp-refresh-minutes", "7.5"])
    assert parsed.auto_cdp_login is True
    assert parsed.cdp_refresh_minutes == 7.5


def test_multi_account_isolation_and_usage_quota_detection(tmp_path: Path) -> None:
    # 1) Legacy root cookie/state migrates seamlessly to 'default' account
    (tmp_path / "cookie.txt").write_text("SID=legacy_sid; __Secure-1PSID=legacy_1p\n", encoding="utf-8")
    (tmp_path / "session_state.json").write_text(
        json.dumps({"logged_in": True, "account_email": "main@example.com", "auto_route": True, "auto_route_model": "smart"}),
        encoding="utf-8",
    )
    assert web_relay_store.get_active_account_id(base_dir=tmp_path) == "default"
    assert "legacy_sid" in web_relay_store.load_cookie(base_dir=tmp_path)
    assert web_relay_store.load_state(base_dir=tmp_path)["account_email"] == "main@example.com"

    # Relay coords are isolated per account (no cross-account Error 13)
    web_relay_store.save_relay("sess-1", {"conversation_id": "c_acct1", "parent_request_id": "r1"}, base_dir=tmp_path)

    # 2) Add second account, switch to it, save separate cookie/state, preserve global auto_route*
    web_relay_store.create_or_update_account("akun2", label="Backup", authuser="1", activate=True, base_dir=tmp_path)
    assert web_relay_store.get_active_account_id(base_dir=tmp_path) == "akun2"
    assert web_relay_store.load_cookie(base_dir=tmp_path) == ""
    assert web_relay_store.load_state(base_dir=tmp_path)["auto_route_model"] == "smart"
    assert web_relay_store.load_relay("sess-1", base_dir=tmp_path)["conversation_id"] == ""

    web_relay_store.save_cookie("SID=acct2_sid; __Secure-1PSID=acct2_1p", base_dir=tmp_path)
    web_relay_store.update_state({"logged_in": True, "account_email": "backup@example.com"}, base_dir=tmp_path)
    web_relay_store.save_relay("sess-1", {"conversation_id": "c_acct2", "parent_request_id": "r2"}, base_dir=tmp_path)

    # Isolated CDP profiles
    assert web_relay_store.resolve_account_browser_profile("default", base_dir=tmp_path, ensure=False).name == "browser_profile"
    p2 = web_relay_store.resolve_account_browser_profile("akun2", base_dir=tmp_path, ensure=False)
    assert p2.parent.name == "akun2" and p2.name == "browser_profile"

    # 3) Usage & rate-limit/quota detection per account
    u1 = web_relay_store.record_web_relay_usage(
        model="MODE_CATEGORY_FAST",
        status="completed",
        prompt_chars=400,
        output_chars=800,
        elapsed=1.5,
        http_status="200",
        account_id="akun2",
        base_dir=tmp_path,
    )
    assert u1["total_requests"] == 1
    assert u1["by_model"]["fast"]["requests"] == 1
    assert u1["quota_status"] == "ok"

    u2 = web_relay_store.record_web_relay_usage(
        model="MODE_CATEGORY_PRO",
        status="failed",
        prompt_chars=200,
        output_chars=0,
        elapsed=0.4,
        http_status="429",
        errors=[{"code": 429, "message": "Too Many Requests / RESOURCE_EXHAUSTED"}],
        account_id="akun2",
        base_dir=tmp_path,
    )
    assert u2["rate_limited_count"] == 1
    assert u2["quota_status"] == "rate_limited"
    assert u2["rate_limit_active"] is True

    # Switching back restores default account's cookie & relay coordinates cleanly
    web_relay_store.set_active_account("default", base_dir=tmp_path)
    assert "legacy_sid" in web_relay_store.load_cookie(base_dir=tmp_path)
    assert web_relay_store.load_relay("sess-1", base_dir=tmp_path)["conversation_id"] == "c_acct1"
    accts = web_relay_store.list_accounts(base_dir=tmp_path)
    assert len(accts) == 2
    by_id = {a["account_id"]: a for a in accts}
    assert by_id["default"]["is_active"] is True
    assert by_id["akun2"]["quota_status"] == "rate_limited"

    # Deleting non-active account works cleanly
    active_after_del = web_relay_store.delete_account("akun2", base_dir=tmp_path)
    assert active_after_del == "default"
    assert len(web_relay_store.list_accounts(base_dir=tmp_path)) == 1

    # Legacy relay without account_id returns empty coords when active account is not 'default'
    web_relay_store.create_or_update_account("acct_other", activate=True, base_dir=tmp_path)
    legacy_rel_path = web_relay_store.relays_dir_path(tmp_path) / "legacy-r1.json"
    legacy_rel_path.write_text(
        json.dumps({"relay_id": "legacy-r1", "conversation_id": "c_old_default", "parent_request_id": "r_old"}),
        encoding="utf-8",
    )
    loaded_other = web_relay_store.load_relay("legacy-r1", base_dir=tmp_path)
    assert loaded_other["conversation_id"] == ""


def test_stream_generate_err_13_refreshes_leaf_without_new_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "1")
    web_relay_store.save_cookie("__Secure-1PSID=ok; SAPISID=xyz", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "sid_1",
            "snlm0e": "at_1",
            "rpc_prefix": "/_/BardChatUi",
            "gql_sub_unavailable": True,
            "available_models": [{"id": "m_fast", "name": "4 Hydrogen", "mode_category": "MODE_CATEGORY_FAST"}],
        },
        base_dir=tmp_path,
    )
    web_relay_store.save_relay(
        "sess-reuse",
        {"conversation_id": "c_existing", "parent_request_id": "r_stale", "parent_response_id": "rc_stale"},
        base_dir=tmp_path,
    )

    sg_bodies: list[str] = []

    def _fake_sg(**kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        sg_bodies.append(kwargs["body"])
        if len(sg_bodies) == 1:
            return "200", "", [{"error": {"code": 13, "message": "StreamGenerate RPC error 13"}}], False, "", False
        return (
            "200",
            "",
            [
                {
                    "data": {
                        "generate": {
                            "conversationId": "c_existing",
                            "requestId": "r_new",
                            "responseId": "rc_new",
                            "phase": "COMPLETED",
                            "text": "Continued cleanly in existing chat",
                        }
                    }
                }
            ],
            False,
            "",
            False,
        )

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "sync_session", lambda **kw: {"snlm0e": "at_2", "f_sid": "sid_1", "bl": "boq_1"})
    monkeypatch.setattr(
        web_relay_client,
        "fetch_conversation_turns",
        lambda cid, st, ck, limit=3, timeout=15: [
            {"conversationId": "c_existing", "requestId": "r_fresh_leaf", "responseId": "rc_fresh_leaf"}
        ],
    )
    res = web_relay_client.stream_gemini_turn(
        prompt="continue thread",
        model="fast",
        relay_id="sess-reuse",
        base_dir=tmp_path,
    )
    assert res["ok"] is True
    assert len(sg_bodies) == 2
    assert "r_fresh_leaf" in sg_bodies[1]
    assert res["summary"]["conversationId"] == "c_existing"
    assert web_relay_store.load_relay("sess-reuse", base_dir=tmp_path)["conversation_id"] == "c_existing"


def test_workspace_relay_id_and_rotation_with_mandatory_handover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_a = tmp_path / "proj_alpha"
    ws_b = tmp_path / "proj_beta"
    ws_a.mkdir()
    ws_b.mkdir()
    rid_a1 = web_relay_store.build_workspace_relay_id(ws_a)
    rid_a2 = web_relay_store.build_workspace_relay_id(str(ws_a) + "/")
    rid_b = web_relay_store.build_workspace_relay_id(ws_b)
    rid_proj = web_relay_store.build_workspace_relay_id(ws_a, project_tag="sub-app")
    assert rid_a1.startswith("ws_")
    assert rid_a1 == rid_a2
    assert rid_a1 != rid_b
    assert rid_proj.startswith(f"{rid_a1}__sub-app")
    assert web_relay_store.build_workspace_relay_id("", fallback_id="conv-fb") == "conv-fb"

    with pytest.raises(ValueError):
        web_relay_store.rotate_relay_session(rid_a1, summary="   ", base_dir=tmp_path)

    web_relay_store.save_cookie("__Secure-1PSID=ok; SAPISID=xyz", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "sid_1",
            "snlm0e": "at_1",
            "rpc_prefix": "/_/BardChatUi",
            "gql_sub_unavailable": True,
            "available_models": [{"id": "m_fast", "name": "4 Hydrogen", "mode_category": "MODE_CATEGORY_FAST"}],
        },
        base_dir=tmp_path,
    )

    prompts_seen: list[str] = []
    cids_sent: list[str] = []
    turn_seq = 0

    def _fake_sg(**kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        nonlocal turn_seq
        turn_seq += 1
        body_str = urllib.parse.unquote_plus(kwargs["body"])
        prompts_seen.append(body_str)
        if "c_ws_gen1" in body_str:
            cids_sent.append("c_ws_gen1")
        else:
            cids_sent.append("new")
        if "Ringkas sesi workspace ini" in body_str:
            return (
                "200",
                "",
                [
                    {
                        "data": {
                            "generate": {
                                "phase": "COMPLETED",
                                "turn": {
                                    "currentTurnIdentifiers": {
                                        "conversationId": "c_ws_gen1",
                                        "requestId": "r_sum",
                                        "responseId": "rc_sum",
                                    },
                                    "response": {
                                        "modelResponses": [
                                            {
                                                "responseId": "rc_sum",
                                                "markdownResponse": "Summary: file hook.py already audited; next edit smart_router.py.",
                                            }
                                        ]
                                    },
                                },
                            }
                        }
                    }
                ],
                False,
                "",
                False,
            )
        cid_out = "c_ws_gen1" if turn_seq <= 2 else "c_ws_gen2"
        return (
            "200",
            "",
            [
                {
                    "data": {
                        "generate": {
                            "phase": "COMPLETED",
                            "turn": {
                                "currentTurnIdentifiers": {
                                    "conversationId": cid_out,
                                    "requestId": f"r_{turn_seq}",
                                    "responseId": f"rc_{turn_seq}",
                                },
                                "response": {
                                    "modelResponses": [
                                        {
                                            "responseId": f"rc_{turn_seq}",
                                            "markdownResponse": f"Answer turn {turn_seq}",
                                        }
                                    ]
                                },
                            },
                        }
                    }
                }
            ],
            False,
            "",
            False,
        )

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)

    r1 = web_relay_client.stream_gemini_turn(
        prompt="Turn 1 initial",
        model="fast",
        relay_id=rid_a1,
        workspace_path=str(ws_a),
        max_turns=2,
        base_dir=tmp_path,
    )
    assert r1["summary"]["conversationId"] == "c_ws_gen1"

    r2 = web_relay_client.stream_gemini_turn(
        prompt="Turn 2 reuse same workspace chat",
        model="fast",
        relay_id=rid_a1,
        workspace_path=str(ws_a),
        max_turns=2,
        base_dir=tmp_path,
    )
    assert r2["summary"]["conversationId"] == "c_ws_gen1"
    assert cids_sent[1] == "c_ws_gen1"

    # Turn 3 hits max_turns=2 -> asks existing chat for summary, rotates to c_ws_gen2, injects handover summary
    r3 = web_relay_client.stream_gemini_turn(
        prompt="Turn 3 after context limit",
        model="fast",
        relay_id=rid_a1,
        workspace_path=str(ws_a),
        max_turns=2,
        base_dir=tmp_path,
    )
    assert r3["summary"]["conversationId"] == "c_ws_gen2"
    assert "Workspace Context Handover Summary (Chat Gen 2)" in prompts_seen[-1]
    assert "Summary: file hook.py already audited" in prompts_seen[-1]
    rel_after = web_relay_store.load_relay(rid_a1, base_dir=tmp_path)
    assert rel_after["generation"] == 2
    assert rel_after["turn_count"] == 1
    assert "c_ws_gen1" in rel_after["rotated_from_cids"]
    assert rel_after["pending_handover_inject"] is False


def test_mcp_fb_web_chat_defaults_to_workspace_relay_when_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config(data_dir=tmp_path)
    seen_relays: list[str] = []

    def _fake_start(**kwargs: Any) -> dict[str, Any]:
        seen_relays.append(str(kwargs.get("relay_id") or ""))
        return {
            "task_id": "task_ws12345678",
            "status": "completed",
            "relay_id": kwargs.get("relay_id") or "",
            "conversation_id": "c_ws_auto",
            "request_id": "r1",
            "response_id": "rc1",
            "display_text": "ok",
            "text": "ok",
        }

    monkeypatch.setattr(web_relay_client, "start_background_turn", _fake_start)
    monkeypatch.setattr(web_relay_client, "wait_for_task", lambda tid, wait_seconds=0.0: None)

    ws_dir = tmp_path / "my_ws"
    ws_dir.mkdir()
    resp = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "fb_web_chat", "arguments": {"prompt": "cek status", "workspace": str(ws_dir)}},
        },
        cfg,
    )
    data = json.loads(resp["result"]["content"][0]["text"])
    assert data["relay_id"] == web_relay_store.build_workspace_relay_id(ws_dir)
    assert seen_relays[0] == data["relay_id"]
    log_path = web_relay_store.auto_route_log_path(tmp_path / "web_relay")
    assert log_path.is_file()
    log_text = log_path.read_text(encoding="utf-8")
    assert '"router_source":"mcp_server"' in log_text
    assert '"web_model":"auto"' in log_text

    # Explicit new_chat=True leaves relay_id empty so a fresh chat can be created when requested
    mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 100,
            "method": "tools/call",
            "params": {
                "name": "fb_web_chat",
                "arguments": {"prompt": "new proj", "workspace": str(ws_dir), "new_chat": True},
            },
        },
        cfg,
    )
    assert seen_relays[1] == ""


def test_mandatory_cdp_refresh_on_first_and_every_2_web_relay_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_dir = web_relay_store.resolve_account_browser_profile("default", base_dir=tmp_path, ensure=True)
    assert profile_dir.is_dir()

    web_relay_store.save_cookie("__Secure-1PSID=old; SAPISID=xyz", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "sid_1",
            "snlm0e": "at_1",
            "rpc_prefix": "/_/BardChatUi",
            "gql_sub_unavailable": True,
            "available_models": [{"id": "m_fast", "name": "4 Hydrogen", "mode_category": "MODE_CATEGORY_FAST"}],
        },
        base_dir=tmp_path,
    )

    cdp_calls: list[bool] = []
    sync_calls: list[str] = []

    monkeypatch.setattr(web_relay_cdp, "find_cdp_browser", lambda: ("chrome", Path("chrome.exe")))
    monkeypatch.setattr(
        web_relay_client,
        "sync_session",
        lambda *a, **kw: sync_calls.append("sync") or {"logged_in": True, "account_email": "u@example.com"},
    )

    def _fake_cdp_blocking(**kwargs: Any) -> dict[str, Any]:
        cdp_calls.append(bool(kwargs.get("headless")))
        web_relay_store.save_cookie(
            f"__Secure-1PSID=cdp_{len(cdp_calls)}; SAPISID=xyz",
            base_dir=kwargs.get("base_dir"),
            account_id=kwargs.get("account_id"),
        )
        return {"status": "logged_in", "account_email": "u@example.com"}

    monkeypatch.setattr(web_relay_cdp, "login_via_browser_blocking", _fake_cdp_blocking)

    turn_num = 0

    def _fake_sg(**kwargs: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        nonlocal turn_num
        turn_num += 1
        return (
            "200",
            "",
            [
                {
                    "data": {
                        "generate": {
                            "phase": "COMPLETED",
                            "turn": {
                                "currentTurnIdentifiers": {
                                    "conversationId": "c_cdp_ws",
                                    "requestId": f"r_{turn_num}",
                                    "responseId": f"rc_{turn_num}",
                                },
                                "response": {
                                    "modelResponses": [
                                        {"responseId": f"rc_{turn_num}", "markdownResponse": f"ok {turn_num}"}
                                    ]
                                },
                            },
                        }
                    }
                }
            ],
            False,
            "",
            False,
        )

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)

    # Use 1: never_cdp_refreshed -> triggers headless CDP refresh before request, skips sync_session, then records use=1
    web_relay_client.stream_gemini_turn(
        prompt="turn 1", model="fast", relay_id="ws_cdp_1", cdp_max_uses=2, base_dir=tmp_path, _force_cdp_check=True
    )
    assert len(cdp_calls) == 1
    assert cdp_calls[0] is True
    assert sync_calls == []
    assert web_relay_store.load_state(base_dir=tmp_path)["wr_uses_since_cdp_refresh"] == 1

    # Use 2: uses=1 < 2 -> no CDP refresh, records use=2
    web_relay_client.stream_gemini_turn(
        prompt="turn 2", model="fast", relay_id="ws_cdp_1", cdp_max_uses=2, base_dir=tmp_path, _force_cdp_check=True
    )
    assert len(cdp_calls) == 1
    assert web_relay_store.load_state(base_dir=tmp_path)["wr_uses_since_cdp_refresh"] == 2

    # Use 3: uses=2 >= 2 -> triggers headless CDP refresh again before sending, resets to 0 then records use=1
    web_relay_client.stream_gemini_turn(
        prompt="turn 3", model="fast", relay_id="ws_cdp_1", cdp_max_uses=2, base_dir=tmp_path, _force_cdp_check=True
    )
    assert len(cdp_calls) == 2
    assert web_relay_store.load_state(base_dir=tmp_path)["wr_uses_since_cdp_refresh"] == 1
    assert "__Secure-1PSID=cdp_2" in web_relay_store.load_cookie(base_dir=tmp_path)


def test_default_cdp_refresh_triggers_before_every_use(
    tmp_path: Path,
) -> None:
    web_relay_store.save_state({"logged_in": True, "snlm0e": "tok_init"}, base_dir=tmp_path)
    need_1, _, reason_1 = web_relay_store.should_trigger_cdp_refresh(base_dir=tmp_path)
    assert need_1 is True
    assert reason_1 == "never_cdp_refreshed"

    web_relay_store.mark_cdp_refreshed(base_dir=tmp_path)
    need_2, uses_2, reason_2 = web_relay_store.should_trigger_cdp_refresh(base_dir=tmp_path)
    assert need_2 is True
    assert uses_2 == 0
    assert reason_2 == "every_use"

    web_relay_store.record_cdp_relay_use(base_dir=tmp_path)
    need_3, uses_3, reason_3 = web_relay_store.should_trigger_cdp_refresh(base_dir=tmp_path)
    assert need_3 is True
    assert uses_3 == 1
    assert reason_3 == "every_use"


def test_mcp_fb_web_reply_without_task_id_reuses_active_workspace_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config(data_dir=tmp_path)
    relay_dir = tmp_path / "web_relay"
    ws_rid = web_relay_store.build_workspace_relay_id(tmp_path / "repo_active")
    monkeypatch.setenv("FROSTBYTE_WEB_RELAY_DIR", str(relay_dir))
    web_relay_store.update_state({"active_workspace_relay_id": ws_rid}, base_dir=relay_dir)
    web_relay_store.save_relay(
        ws_rid,
        {"conversation_id": "c_ws_persisted", "parent_request_id": "r_prev", "parent_response_id": "rc_prev"},
        base_dir=relay_dir,
    )

    seen_calls: list[dict[str, Any]] = []

    def _fake_start(**kwargs: Any) -> dict[str, Any]:
        seen_calls.append(dict(kwargs))
        return {
            "task_id": "task_rep12345678",
            "status": "completed",
            "relay_id": kwargs.get("relay_id") or "",
            "conversation_id": "c_ws_persisted",
            "request_id": "r_next",
            "response_id": "rc_next",
            "display_text": "replied cleanly",
            "text": "replied cleanly",
        }

    monkeypatch.setattr(web_relay_client, "start_background_turn", _fake_start)
    monkeypatch.setattr(web_relay_client, "wait_for_task", lambda tid, wait_seconds=0.0: None)

    resp = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 101,
            "method": "tools/call",
            "params": {"name": "fb_web_reply", "arguments": {"reply_text": "Lanjutkan", "model": "fast"}},
        },
        cfg,
    )
    data = json.loads(resp["result"]["content"][0]["text"])
    assert data["relay_id"] == ws_rid
    assert seen_calls[0]["relay_id"] == ws_rid


def test_mcp_fb_web_chat_and_status_auto_resolve_needs_context_via_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "repo"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "web_relay_store.py").write_text(
        "def load_relay():\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    (ws / "src" / "frostbyte" / "web_relay_client.py").write_text(
        "def stream_gemini_turn():\n    return {'streamed': True}\n",
        encoding="utf-8",
    )
    cfg = Config(data_dir=tmp_path)
    relay_dir = tmp_path / "web_relay"
    monkeypatch.setenv("FROSTBYTE_WEB_RELAY_DIR", str(relay_dir))
    web_relay_store.save_cookie("__Secure-1PSID=abc; SAPISID=xyz", base_dir=relay_dir)
    web_relay_store.save_state(
        {"logged_in": True, "snlm0e": "tok", "f_sid": "1", "bl": "boq_1"},
        base_dir=relay_dir,
    )
    ws_rid = web_relay_store.build_workspace_relay_id(ws)
    web_relay_store.save_relay(
        ws_rid,
        {"workspace_path": str(ws), "conversation_id": "c_auto1"},
        base_dir=relay_dir,
    )

    from frostbyte import smart_router

    seen_prompts: list[str] = []

    def _fake_stream(**kwargs: Any) -> dict[str, Any]:
        seen_prompts.append(str(kwargs.get("prompt") or ""))
        if len(seen_prompts) == 1:
            txt = (
                "NEEDS_CONTEXT: frostbyte/web_relay_store.py:1-5\n"
                "NEEDS_CONTEXT: frostbyte/web_relay.py:1-5"
            )
            return {
                "ok": True,
                "status": "completed",
                "http_status": "200",
                "timed_out": False,
                "cancelled": False,
                "elapsed": 0.1,
                "stderr": "",
                "meta": {"mode_cat_enum": "MODE_CATEGORY_PRO"},
                "summary": {
                    "conversationId": "c_auto1",
                    "requestId": "r_hop1",
                    "responseId": "rc_hop1",
                    "phases": ["COMPLETED"],
                    "thoughts": [],
                    "status_updates": [],
                    "text": txt,
                    "display_text": txt,
                    "interactive_prompts": [],
                    "errors": [],
                    "modelAttributionName": "4 Neon",
                },
            }
        ans = "Verified: web_relay_store and web_relay_client are present."
        return {
            "ok": True,
            "status": "completed",
            "http_status": "200",
            "timed_out": False,
            "cancelled": False,
            "elapsed": 0.1,
            "stderr": "",
            "meta": {"mode_cat_enum": "MODE_CATEGORY_PRO"},
            "summary": {
                "conversationId": "c_auto1",
                "requestId": "r_hop2",
                "responseId": "rc_hop2",
                "phases": ["COMPLETED"],
                "thoughts": [],
                "status_updates": [],
                "text": ans,
                "display_text": ans,
                "interactive_prompts": [],
                "errors": [],
                "modelAttributionName": "4 Neon",
            },
        }

    monkeypatch.setattr(web_relay_client, "stream_gemini_turn", _fake_stream)
    monkeypatch.setattr(
        smart_router,
        "call_helper_llm_json",
        lambda *a, **kw: {"targets": ["src/frostbyte/web_relay_client.py:1-5"]},
    )

    chat_resp = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 102,
            "method": "tools/call",
            "params": {
                "name": "fb_web_chat",
                "arguments": {"prompt": "Audit web relay", "relay_id": ws_rid, "workspace": str(ws)},
            },
        },
        cfg,
    )
    chat_data = json.loads(chat_resp["result"]["content"][0]["text"])
    assert chat_data["status"] == "completed", chat_data
    assert chat_data["display_text"] == "Verified: web_relay_store and web_relay_client are present."
    assert len(seen_prompts) == 2
    assert "def load_relay" in seen_prompts[1]
    assert "def stream_gemini_turn" in seen_prompts[1]

    # Polling the original Hop-1 task_id via fb_web_status follows next_task_id to Hop-2
    first_task = sorted(web_relay_store.list_tasks(base_dir=relay_dir), key=lambda t: t.get("created_at", ""))[0]
    status_resp = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 103,
            "method": "tools/call",
            "params": {"name": "fb_web_status", "arguments": {"task_id": first_task["task_id"]}},
        },
        cfg,
    )
    status_data = json.loads(status_resp["result"]["content"][0]["text"])
    assert status_data["task_id"] == chat_data["task_id"]
    assert status_data["display_text"] == "Verified: web_relay_store and web_relay_client are present."


def test_relay_max_turns_raised_and_mid_task_check_does_not_burn_turn_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert web_relay_store.DEFAULT_RELAY_MAX_TURNS >= 100
    web_relay_store.save_cookie("__Secure-1PSID=abc; SAPISID=xyz", base_dir=tmp_path)
    web_relay_store.save_state(
        {"logged_in": True, "snlm0e": "tok", "f_sid": "1", "bl": "boq_1", "gql_sub_unavailable": True},
        base_dir=tmp_path,
    )
    web_relay_store.save_relay(
        "ws_mid_check_budget",
        {"conversation_id": "c_mid_keep", "parent_request_id": "r_0", "parent_response_id": "rc_0", "turn_count": 3},
        base_dir=tmp_path,
    )

    def _fake_sg(**kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        return (
            "200",
            "ok",
            [{"conversationId": "c_mid_keep", "requestId": "r_1", "responseId": "rc_1", "text": "ON_TRACK: ok"}],
            False,
            "",
            False,
        )

    def _fake_summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
        it = items[0]
        return {
            "conversationId": str(it["conversationId"]),
            "requestId": str(it["requestId"]),
            "responseId": str(it["responseId"]),
            "phases": ["COMPLETED"],
            "thoughts": [],
            "status_updates": [],
            "text": str(it["text"]),
            "display_text": str(it["text"]),
            "interactive_prompts": [],
            "errors": [],
            "modelAttributionName": "",
            "resolvedModeCategory": "",
        }

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize)
    res = web_relay_client.stream_gemini_turn(
        prompt="[Mid-Task Check | turn=12]\nGoal: fix bug",
        model="fast",
        relay_id="ws_mid_check_budget",
        base_dir=tmp_path,
    )
    assert res["ok"] is True
    rel = web_relay_store.load_relay("ws_mid_check_budget", base_dir=tmp_path)
    assert rel["conversation_id"] == "c_mid_keep"
    assert rel["parent_request_id"] == "r_1"
    assert rel["turn_count"] == 3


def test_canned_err_fallback_preserves_explicit_account_and_uses_reentrant_relay_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    web_relay_store.save_cookie("__Secure-1PSID=acctA; SAPISID=xyz", base_dir=tmp_path, account_id="AcctA")
    web_relay_store.save_state(
        {"logged_in": True, "snlm0e": "tokA", "f_sid": "1", "bl": "boq_1", "gql_sub_unavailable": True},
        base_dir=tmp_path,
        account_id="AcctA",
    )
    web_relay_store.save_cookie("__Secure-1PSID=acctB; SAPISID=xyz", base_dir=tmp_path, account_id="AcctB")
    web_relay_store.save_state(
        {"logged_in": True, "snlm0e": "tokB", "f_sid": "2", "bl": "boq_1", "gql_sub_unavailable": True},
        base_dir=tmp_path,
        account_id="AcctB",
    )
    web_relay_store.set_active_account("AcctB", base_dir=tmp_path)
    web_relay_store.save_relay(
        "ws_acct_keep",
        {"conversation_id": "c_acctA_1", "parent_request_id": "r_a0", "parent_response_id": "rc_a0"},
        base_dir=tmp_path,
        account_id="AcctA",
    )

    seen_models: list[str] = []

    def _fake_sg(**kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        seen_models.append(str(kw.get("url") or ""))
        if len(seen_models) == 1:
            return (
                "200",
                "canned",
                [
                    {
                        "conversationId": "c_acctA_1",
                        "requestId": "r_a1",
                        "responseId": "rc_a1",
                        "text": "I encountered an error doing what you asked. Could you try again?",
                    }
                ],
                False,
                "",
                False,
            )
        return (
            "200",
            "ok",
            [{"conversationId": "c_acctA_1", "requestId": "r_a2", "responseId": "rc_a2", "text": "Recovered cleanly"}],
            False,
            "",
            False,
        )

    def _fake_summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
        it = items[0]
        return {
            "conversationId": str(it["conversationId"]),
            "requestId": str(it["requestId"]),
            "responseId": str(it["responseId"]),
            "phases": ["COMPLETED"],
            "thoughts": [],
            "status_updates": [],
            "text": str(it["text"]),
            "display_text": str(it["text"]),
            "interactive_prompts": [],
            "errors": [],
            "modelAttributionName": "",
            "resolvedModeCategory": "",
        }

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize)
    res = web_relay_client.stream_gemini_turn(
        prompt="Test recovery",
        model="pro",
        relay_id="ws_acct_keep",
        account_id="AcctA",
        base_dir=tmp_path,
    )
    assert res["ok"] is True
    assert res["account_id"] == "AcctA"
    assert len(seen_models) == 2
    rel_a = web_relay_store.load_relay("ws_acct_keep", base_dir=tmp_path, account_id="AcctA")
    assert rel_a["conversation_id"] == "c_acctA_1"
    assert rel_a["parent_request_id"] == "r_a2"
    assert (tmp_path / "relays" / ".ws_acct_keep.turn.lock").is_file()


def test_stream_http_raw_drains_trailing_marker_after_proc_exit(monkeypatch: Any) -> None:
    """When proc exits right as select returns empty, remaining stdout marker bytes must still be drained."""
    payload = b')]}\'\n\n100\n[["wrb.fr",null,"[null,[\\"c1\\",\\"r1\\"],null,null,[[\\"rc1\\",[\\"Hello\\"]]]]"]]\n__FB_HTTP_STATUS__:200'
    chunks = [payload[:90], payload[90:], b""]

    class _FakePipe:
        def fileno(self) -> int:
            return 42

    class _FakeProc:
        def __init__(self) -> None:
            self.stdin = type("S", (), {"write": lambda *a: None, "close": lambda *a: None})()
            self.stdout = _FakePipe()
            self.stderr = type("E", (), {"read": lambda *a: b""})()
            self.returncode = 0
            self._polls = 0

        def poll(self) -> int | None:
            self._polls += 1
            return 0 if self._polls >= 1 else None

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    class _FakeSelector:
        def __init__(self) -> None:
            self.calls = 0

        def select(self, timeout: float | None = None) -> list[bool]:
            self.calls += 1
            # First call yields first chunk; second call simulates timeout right as proc exits;
            # third call (timeout=0.0 during drain) yields trailing marker bytes.
            if self.calls == 2:
                return []
            return [True]

        def close(self) -> None:
            pass

    monkeypatch.setattr(web_relay_client.subprocess, "Popen", lambda *a, **kw: _FakeProc())
    monkeypatch.setattr(web_relay_client, "_pipe_selector", lambda fd: _FakeSelector())
    monkeypatch.setattr(web_relay_client.os, "read", lambda fd, n: chunks.pop(0) if chunks else b"")

    http_status, _body, items, timed_out, stderr_text, cancelled = web_relay_client._stream_http_raw_impl(
        url="https://example.invalid",
        headers=[],
        body="{}",
        timeout=30,
        parser=web_relay_client.StreamGenerateStreamParser(),
    )
    assert http_status == "200"
    assert not timed_out and not cancelled and stderr_text == ""
    assert any(it.get("data", {}).get("generate", {}).get("turn") for it in items)


def test_stream_gemini_turn_accepts_unmarked_valid_stream_without_errors(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """If http_status is empty (missing write-out marker) but valid text arrived with zero errors/stderr, mark completed."""
    web_relay_store.save_cookie("__Secure-1PSID=test; SAPISID=test", base_dir=tmp_path)
    web_relay_store.update_state(
        {"logged_in": True, "snlm0e": "at1", "cfb2h": "boq_1", "fdrfje": "123", "gql_sub_unavailable": True},
        base_dir=tmp_path,
    )
    inner = json.dumps([None, ["c_unm", "r_unm"], None, None, [["rc_unm", ["Complete 4272-char answer"]]]])
    raw_partial = ")]}'\n\n100\n" + json.dumps([["wrb.fr", None, inner]]) + "\n"
    items_partial = web_relay_client.decode_stream_generate_items(raw_partial)

    monkeypatch.setattr(
        web_relay_client,
        "_stream_generate_http_callback",
        lambda **kw: ("", raw_partial, items_partial, False, "", False),
    )
    res_ok = web_relay_client.stream_gemini_turn(prompt="hello", model="fast", base_dir=tmp_path)
    assert res_ok["ok"] is True
    assert res_ok["status"] == "completed"
    assert res_ok["summary"]["display_text"] == "Complete 4272-char answer"

    # Empty http_status WITH stderr or empty text must still fail
    monkeypatch.setattr(
        web_relay_client,
        "_stream_generate_http_callback",
        lambda **kw: ("", raw_partial, items_partial, False, "curl: (92) HTTP/2 stream error", False),
    )
    res_err = web_relay_client.stream_gemini_turn(prompt="hello", model="fast", base_dir=tmp_path)
    assert res_err["ok"] is False
    assert res_err["status"] == "failed"


def test_stream_http_raw_impl_uses_headroom_max_time_beyond_idle_timeout(
    monkeypatch: Any,
) -> None:
    """curl max-time must exceed idle_timeout + 15 so active thinking streams aren't killed at ~125s."""
    seen_cfg: dict[str, str] = {}

    class _FakeStdin:
        def write(self, data: bytes) -> int:
            seen_cfg["cfg"] = data.decode("utf-8", errors="replace")
            return len(data)

        def close(self) -> None:
            pass

    class _FakeStdout:
        def fileno(self) -> int:
            return 101

    class _FakeStderr:
        def read(self) -> bytes:
            return b""

    class _FakeProc:
        returncode = 0
        stdin = _FakeStdin()
        stdout = _FakeStdout()
        stderr = _FakeStderr()

        def poll(self) -> int:
            return 0

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    class _FakeSelector:
        def select(self, timeout: float | None = None) -> list[bool]:
            return [True]

        def close(self) -> None:
            pass

    chunks = [b")]}\'\n\n[]\n__FB_HTTP_STATUS__:200\n"]
    monkeypatch.setattr(web_relay_client.subprocess, "Popen", lambda *a, **kw: _FakeProc())
    monkeypatch.setattr(web_relay_client, "_pipe_selector", lambda fd: _FakeSelector())
    monkeypatch.setattr(web_relay_client.os, "read", lambda fd, n: chunks.pop(0) if chunks else b"")

    http_status, _body, _items, timed_out, _stderr, _cancelled = web_relay_client._stream_http_raw_impl(
        url="https://example.invalid",
        headers=[],
        body="{}",
        timeout=110,
        parser=web_relay_client.StreamGenerateStreamParser(),
    )
    assert http_status == "200"
    assert not timed_out
    m = re.search(r"max-time\s*=\s*(\d+)", seen_cfg.get("cfg", ""))
    assert m is not None
    assert int(m.group(1)) >= 280


def test_stream_gemini_turn_retries_once_on_pre_first_byte_disconnect(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Transient empty-body pre-first-byte disconnects should retry once cleanly."""
    web_relay_store.save_cookie("__Secure-1PSID=test; SAPISID=test", base_dir=tmp_path)
    web_relay_store.update_state(
        {"logged_in": True, "snlm0e": "at1", "cfb2h": "boq_1", "fdrfje": "123", "gql_sub_unavailable": True},
        base_dir=tmp_path,
    )
    inner = json.dumps([None, ["c_r1", "r_r1"], None, None, [["rc_r1", ["Recovered answer"]]]])
    raw_ok = ")]}'\n\n100\n" + json.dumps([["wrb.fr", None, inner]]) + "\n"
    items_ok = web_relay_client.decode_stream_generate_items(raw_ok)

    calls = {"n": 0}

    def _fake_sg(**_kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        calls["n"] += 1
        if calls["n"] == 1:
            return ("000", "", [], False, "curl: (52) Empty reply from server", False)
        return ("200", raw_ok, items_ok, False, "", False)

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client.time, "sleep", lambda _s: None)
    res = web_relay_client.stream_gemini_turn(prompt="hello", model="fast", timeout=60, base_dir=tmp_path)
    assert calls["n"] == 2
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["summary"]["display_text"] == "Recovered answer"


def test_stream_gemini_turn_canned_error_fallback_avoids_outer_lock_reentry(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Canned-error fallback must call _stream_gemini_turn_unlocked without re-entering outer stream_gemini_turn."""
    web_relay_store.save_cookie("__Secure-1PSID=test; SAPISID=test", base_dir=tmp_path)
    web_relay_store.update_state(
        {"logged_in": True, "snlm0e": "at1", "cfb2h": "boq_1", "fdrfje": "123", "gql_sub_unavailable": True},
        base_dir=tmp_path,
    )
    inner_canned = json.dumps([None, ["c_c1", "r_c1"], None, None, [["rc_c1", ["I seem to be encountering an error. Can I try something else for you?"]]]])
    raw_canned = ")]}'\n\n100\n" + json.dumps([["wrb.fr", None, inner_canned]]) + "\n"
    items_canned = web_relay_client.decode_stream_generate_items(raw_canned)

    inner_ok = json.dumps([None, ["c_c1", "r_c2"], None, None, [["rc_c2", ["Recovered on auto"]]]])
    raw_ok = ")]}'\n\n100\n" + json.dumps([["wrb.fr", None, inner_ok]]) + "\n"
    items_ok = web_relay_client.decode_stream_generate_items(raw_ok)

    seq = {"n": 0}

    def _fake_sg(**_kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        seq["n"] += 1
        if seq["n"] == 1:
            return ("200", raw_canned, items_canned, False, "", False)
        return ("200", raw_ok, items_ok, False, "", False)

    lock_entries = {"n": 0}
    orig_get_lock = web_relay_client._get_relay_lock

    def _counting_lock(*a: Any, **kw: Any) -> Any:
        lock_entries["n"] += 1
        return orig_get_lock(*a, **kw)

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "_get_relay_lock", _counting_lock)
    res = web_relay_client.stream_gemini_turn(
        prompt="hello", model="pro", relay_id="r-canned", timeout=60, base_dir=tmp_path
    )
    assert lock_entries["n"] == 1
    assert res["ok"] is True
    assert res["summary"]["display_text"] == "Recovered on auto"


def test_list_tasks_throttles_orphan_reap_and_orders_by_mtime(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """list_tasks must throttle auto-reap to 60s and return tasks ordered newest-first via os.scandir."""
    import os
    import time as _time

    t_old = web_relay_store.create_task(prompt="old", relay_id="r_old", base_dir=tmp_path)
    t_new = web_relay_store.create_task(prompt="new", relay_id="r_new", base_dir=tmp_path)
    old_path, _ = web_relay_store._task_paths(t_old["task_id"], tmp_path)
    new_path, _ = web_relay_store._task_paths(t_new["task_id"], tmp_path)
    now_wall = _time.time()
    os.utime(old_path, (now_wall - 120, now_wall - 120))
    os.utime(new_path, (now_wall - 30, now_wall - 30))

    reap_calls: list[float] = []
    orig_reap = web_relay_store.reap_orphaned_running_tasks

    def _spy_reap(*, max_age_seconds: float = 1800.0, reason: str = "...", base_dir: Path | str | None = None) -> int:
        reap_calls.append(max_age_seconds)
        return orig_reap(max_age_seconds=max_age_seconds, reason=reason, base_dir=base_dir)

    clock = {"now": 1000.0}
    monkeypatch.setattr(web_relay_store.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(web_relay_store, "reap_orphaned_running_tasks", _spy_reap)

    tdir = web_relay_store.tasks_dir_path(tmp_path)
    web_relay_store._LAST_ORPHAN_REAP_TS.pop(tdir, None)

    listed_1 = web_relay_store.list_tasks(limit=10, base_dir=tmp_path)
    assert [t["task_id"] for t in listed_1] == [t_new["task_id"], t_old["task_id"]]
    assert len(reap_calls) == 1

    clock["now"] += 10.0  # within 60s cooldown
    listed_2 = web_relay_store.list_tasks(limit=10, base_dir=tmp_path)
    assert [t["task_id"] for t in listed_2] == [t_new["task_id"], t_old["task_id"]]
    assert len(reap_calls) == 1

    clock["now"] += web_relay_store._ORPHAN_REAP_COOLDOWN_SECONDS + 1.0
    web_relay_store.list_tasks(limit=10, base_dir=tmp_path)
    assert len(reap_calls) == 2

    # Direct reap with max_age_seconds=0.0 bypasses list_tasks cooldown and reaps immediately
    reaped = orig_reap(max_age_seconds=0.0, base_dir=tmp_path)
    assert reaped == 2
    assert web_relay_store.load_task(t_old["task_id"], base_dir=tmp_path)["status"] == "failed"

    # Terminal tasks are cached in _TERMINAL_REAP_SEEN so a subsequent reap returns 0 cleanly
    assert orig_reap(max_age_seconds=0.0, base_dir=tmp_path) == 0
    # Re-opening / updating a task to running invalidates _TERMINAL_REAP_SEEN for that task
    web_relay_store.update_task(t_old["task_id"], {"status": "running"}, base_dir=tmp_path)
    assert orig_reap(max_age_seconds=0.0, base_dir=tmp_path) == 1
    assert web_relay_store.load_task(t_old["task_id"], base_dir=tmp_path)["status"] == "failed"


def test_run_stream_with_disconnect_retry_propagates_max_total_timeout(
    monkeypatch: Any,
) -> None:
    """_run_stream_with_disconnect_retry must cap idle timeout to idle_cap and propagate _STREAM_MAX_TOTAL_LOCAL."""
    seen: list[dict[str, Any]] = []

    class _CaptureCurlCfg(RuntimeError):
        pass

    def _fake_curl_cfg(**kwargs: Any) -> str:
        seen.append({"cfg_timeout": kwargs.get("timeout"), "connect_timeout": kwargs.get("connect_timeout")})
        raise _CaptureCurlCfg("stop")

    monkeypatch.setattr(web_relay_client, "_format_curl_config", _fake_curl_cfg)

    def _wrapped_stream(**kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        seen.append(
            {
                "idle_timeout_arg": kw["timeout"],
                "local_cap": getattr(web_relay_client._STREAM_MAX_TOTAL_LOCAL, "max_total_timeout", None),
            }
        )
        try:
            web_relay_client._stream_http_raw_impl(**kw)
        except _CaptureCurlCfg:
            pass
        return ("200", "ok", [{"text": "done"}], False, "", False)

    assert getattr(web_relay_client._STREAM_MAX_TOTAL_LOCAL, "max_total_timeout", None) is None
    res = web_relay_client._run_stream_with_disconnect_retry(
        _wrapped_stream,
        url="https://gemini.google.com/stream",
        headers=[],
        body="{}",
        timeout_fn=lambda: 240,
        rem_fn=lambda _m: 240,
        idle_cap=120,
    )
    assert res[0] == "200"
    assert seen[0]["idle_timeout_arg"] == 120
    assert seen[0]["local_cap"] == 255
    assert seen[1]["cfg_timeout"] == 255
    assert getattr(web_relay_client._STREAM_MAX_TOTAL_LOCAL, "max_total_timeout", None) is None


def test_stream_gemini_turn_uses_shared_deadline_for_canned_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    calls: list[int] = []

    def _fake_sg(**_kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        calls.append(1)
        if len(calls) == 1:
            return (
                "200",
                "ok",
                [{"text": "I'm having a hard time fulfilling your request. Can I help you with something else instead?"}],
                False,
                "",
                False,
            )
        return ("200", "ok", [{"text": "Recovered after fallback"}], False, "", False)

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
            "modelAttributionName": "MODE_CATEGORY_FAST",
            "resolvedModeCategory": "",
        }

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize)
    deadlines: list[float | None] = []
    orig_unlocked = web_relay_client._stream_gemini_turn_unlocked

    def _wrapped(**kwargs: Any) -> dict[str, Any]:
        deadlines.append(kwargs.get("_deadline"))
        return orig_unlocked(**kwargs)

    monkeypatch.setattr(web_relay_client, "_stream_gemini_turn_unlocked", _wrapped)
    res = web_relay_client.stream_gemini_turn(prompt="review diff", model="fast", timeout=60, base_dir=tmp_path)
    assert res["ok"] is True
    assert res["summary"]["display_text"] == "Recovered after fallback"
    # The canned answer is now absorbed by an in-turn retry, so the whole turn
    # runs under a single deadline and never re-enters the lock.
    assert len(calls) == 2
    assert len(deadlines) == 1
    assert deadlines[0] is not None


def test_default_relay_char_budget_forces_rotation() -> None:
    # proactive rotation budget (u12/u15: latency degrades long before 450k)
    assert web_relay_store.DEFAULT_RELAY_MAX_CHARS == 280_000
    need, reason = web_relay_store.should_rotate_relay(
        {
            "conversation_id": "c_big",
            "turn_count": 20,
            "approx_chars": web_relay_store.DEFAULT_RELAY_MAX_CHARS,
        }
    )
    assert need is True
    assert reason.startswith("char_limit:")


def test_cancel_task_marks_running_task_timed_out(tmp_path: Path) -> None:
    task = web_relay_store.create_task(prompt="long audit", base_dir=tmp_path)
    out = web_relay_client.cancel_task(
        task["task_id"],
        status="timed_out",
        reason="watchdog timeout",
        base_dir=tmp_path,
    )
    assert isinstance(out, dict)
    assert out["status"] == "timed_out"
    assert out["timed_out"] is True
    assert any("watchdog timeout" in str(e.get("message") or "") for e in out["errors"])


def test_indonesian_canned_refusal_triggers_fallback_and_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Indonesian Gemini Web canned refusals must be detected and trigger auto fallback."""
    refusal = "Sebagai model bahasa, saya tidak dirancang untuk membantu soal itu."
    assert web_relay_client.is_canned_gemini_error_text(refusal) is True
    assert web_relay_client.is_canned_gemini_error_text("  " + refusal + "\n") is True

    web_relay_store.save_cookie("__Secure-1PSID=test; SAPISID=test", base_dir=tmp_path)
    web_relay_store.update_state(
        {"logged_in": True, "snlm0e": "at1", "cfb2h": "boq_1", "fdrfje": "123", "gql_sub_unavailable": True},
        base_dir=tmp_path,
    )
    inner_canned = json.dumps([None, ["c_id1", "r_id1"], None, None, [["rc_id1", [refusal]]]])
    raw_canned = ")]}'\n\n100\n" + json.dumps([["wrb.fr", None, inner_canned]]) + "\n"
    items_canned = web_relay_client.decode_stream_generate_items(raw_canned)

    inner_ok = json.dumps([None, ["c_id1", "r_id2"], None, None, [["rc_id2", ["Jawaban valid setelah fallback"]]]])
    raw_ok = ")]}'\n\n100\n" + json.dumps([["wrb.fr", None, inner_ok]]) + "\n"
    items_ok = web_relay_client.decode_stream_generate_items(raw_ok)

    calls = {"n": 0}

    def _fake_sg(**_kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        calls["n"] += 1
        if calls["n"] == 1:
            return ("200", raw_canned, items_canned, False, "", False)
        return ("200", raw_ok, items_ok, False, "", False)

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    res = web_relay_client.stream_gemini_turn(
        prompt="audit", model="pro", relay_id="r-id-canned", timeout=60, base_dir=tmp_path
    )
    assert calls["n"] == 2
    assert res["ok"] is True
    assert res["summary"]["display_text"] == "Jawaban valid setelah fallback"


def test_stream_gemini_turn_falls_back_to_auto_on_quota_429(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
                {"id": "1111222233334444", "name": "4 Hydrogen", "mode_category": "MODE_CATEGORY_FAST", "mode_category_num": 1},
            ],
        },
        base_dir=tmp_path,
    )
    calls: list[int] = []

    def _fake_sg(**_kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        calls.append(1)
        if len(calls) == 1:
            return ("429", "quota exceeded", [{"text": "quota exceeded for this model"}], False, "", False)
        return ("200", "ok", [{"text": "Auto answered after quota"}], False, "", False)

    def _fake_summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
        txt = str(items[0]["text"])
        return {
            "conversationId": "c_q1",
            "requestId": "r_q1",
            "responseId": "rc_q1",
            "phases": ["COMPLETED"],
            "thoughts": [],
            "status_updates": [],
            "text": txt,
            "display_text": txt,
            "interactive_prompts": [],
            "errors": [],
            "modelAttributionName": "MODE_CATEGORY_FAST",
            "resolvedModeCategory": "",
        }

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client, "summarize_graphql_items", _fake_summarize)
    res = web_relay_client.stream_gemini_turn(
        prompt="audit", model="fast", timeout=60, base_dir=tmp_path
    )
    assert len(calls) == 2
    assert res["ok"] is True
    assert res["meta"]["mode_cat_enum"] == "MODE_CATEGORY_AUTO"
    assert res["summary"]["display_text"] == "Auto answered after quota"


def test_cdp_precheck_backoff_and_outside_relay_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient CDP failure triggers backoff without holding relay_turn_lock."""
    web_relay_client._reset_cdp_backoff(base_dir=tmp_path)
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

    events: list[str] = []
    cdp_calls: list[dict[str, Any]] = []

    def _fake_cdp_refresh(**kwargs: Any) -> dict[str, Any]:
        cdp_calls.append(kwargs)
        events.append("cdp_check")
        return {"triggered": True, "status": "error", "logged_in": False, "error": "cdp_port_unreachable"}

    orig_get_lock = web_relay_client._get_relay_lock

    def _tracked_get_lock(relay_id: str, base_dir: Path | str | None, *, timeout_sec: float = 120.0) -> Any:
        events.append("acquire_lock")
        return orig_get_lock(relay_id, base_dir, timeout_sec=timeout_sec)

    ok_payload = [None, ["c_1", "r_1"], None, None, [["rc_1", ["OK"], None, None, None, None, None, None, [2]]], None, None, None, "r_1"]
    ok_raw = ")]}'\n\n80\n" + json.dumps([["wrb.fr", None, json.dumps(ok_payload)]]) + "\n"
    monkeypatch.setattr(web_relay_cdp, "maybe_refresh_cdp_before_use", _fake_cdp_refresh)
    monkeypatch.setattr(web_relay_client, "_get_relay_lock", _tracked_get_lock)
    monkeypatch.setattr(
        web_relay_client,
        "_stream_generate_http_callback",
        lambda **_kw: ("200", ok_raw, web_relay_client.decode_stream_generate_items(ok_raw), False, "", False),
    )

    res1 = web_relay_client.stream_gemini_turn(
        prompt="turn 1", model="fast", relay_id="r_cdp_lock", timeout=60, base_dir=tmp_path, _force_cdp_check=True
    )
    res2 = web_relay_client.stream_gemini_turn(
        prompt="turn 2", model="fast", relay_id="r_cdp_lock", timeout=60, base_dir=tmp_path, _force_cdp_check=True
    )
    assert res1["ok"] is True
    assert res2["ok"] is True
    # Only 1 CDP pre-check was executed; turn 2 was skipped by backoff.
    assert len(cdp_calls) == 1
    # CDP pre-check ran BEFORE acquiring relay_turn_lock.
    assert events[:2] == ["cdp_check", "acquire_lock"]
    web_relay_client._reset_cdp_backoff(base_dir=tmp_path)


def test_cdp_recovery_with_backoff_preserves_parent_response_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Post-failure CDP recovery retries with backoff and preserves original parent_response_id."""
    web_relay_client._reset_cdp_backoff(base_dir=tmp_path)
    web_relay_store.save_cookie("__Secure-1PSID=old; SAPISID=old", base_dir=tmp_path)
    web_relay_store.save_state(
        {
            "logged_in": True,
            "bl": "boq_1",
            "f_sid": "123",
            "snlm0e": "at_old",
            "gql_sub_unavailable": True,
        },
        base_dir=tmp_path,
    )
    web_relay_store.save_relay(
        "r_preserve",
        {
            "conversation_id": "c_orig",
            "parent_request_id": "r_orig",
            "parent_response_id": "rc_orig",
        },
        base_dir=tmp_path,
    )

    err13_raw = ")]}'\n\n39\n" + json.dumps([["wrb.fr", None, None, None, None, [13]]]) + "\n"
    ok_payload = [None, ["c_orig", "r_new"], None, None, [["rc_new", ["Recovered with parent"], None, None, None, None, None, None, [2]]], None, None, None, "r_new"]
    ok_raw = ")]}'\n\n120\n" + json.dumps([["wrb.fr", None, json.dumps(ok_payload)]]) + "\n"

    cdp_attempts = {"n": 0}
    sg_bodies: list[str] = []

    def _fake_cdp_refresh(*, force: bool = False, **_kw: Any) -> dict[str, Any]:
        if not force:
            return {"triggered": False, "status": "fresh", "logged_in": True}
        cdp_attempts["n"] += 1
        if cdp_attempts["n"] == 1:
            return {"triggered": True, "status": "error", "logged_in": False, "error": "transient_ws_drop"}
        web_relay_store.save_cookie("__Secure-1PSID=fresh; SAPISID=fresh", base_dir=tmp_path)
        web_relay_store.update_state({"snlm0e": "at_fresh", "logged_in": True}, base_dir=tmp_path)
        return {"triggered": True, "status": "logged_in", "logged_in": True}

    def _fake_sg(*, body: str, headers: list[str], **_kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        decoded = urllib.parse.unquote_plus(body)
        sg_bodies.append(decoded)
        cookie_hdr = next((h for h in headers if h.startswith("Cookie:")), "")
        if "fresh" not in cookie_hdr:
            # First two attempts (initial + SG err-13 retry) fail with err13 / 401
            if len(sg_bodies) == 1:
                return ("200", err13_raw, web_relay_client.decode_stream_generate_items(err13_raw), False, "", False)
            return ("401", "unauthorized", [], False, "", False)
        return ("200", ok_raw, web_relay_client.decode_stream_generate_items(ok_raw), False, "", False)

    monkeypatch.setattr(web_relay_cdp, "maybe_refresh_cdp_before_use", _fake_cdp_refresh)
    monkeypatch.setattr(web_relay_client, "sync_session", lambda **kw: {"snlm0e": "at_old", "f_sid": "123", "bl": "boq_1"})
    monkeypatch.setattr(web_relay_client, "fetch_conversation_turns", lambda *_a, **_kw: [])
    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _fake_sg)
    monkeypatch.setattr(web_relay_client.time, "sleep", lambda _s: None)

    res = web_relay_client.stream_gemini_turn(
        prompt="continue", model="fast", relay_id="r_preserve", timeout=60, base_dir=tmp_path, _force_cdp_check=True
    )
    assert res["ok"] is True
    assert res["summary"]["display_text"] == "Recovered with parent"
    assert cdp_attempts["n"] == 2
    # The final recovered SG call must still carry original parent_response_id ("rc_orig"), NOT "".
    assert "rc_orig" in sg_bodies[-1]
    saved = web_relay_store.load_relay("r_preserve", base_dir=tmp_path)
    assert saved["parent_response_id"] == "rc_new"
    web_relay_client._reset_cdp_backoff(base_dir=tmp_path)


def test_failed_turn_does_not_overwrite_parent_response_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed or timed-out turn must not overwrite saved parent_response_id in relay store."""
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {"logged_in": True, "bl": "boq_1", "f_sid": "123", "snlm0e": "at_1", "gql_sub_unavailable": True},
        base_dir=tmp_path,
    )
    web_relay_store.save_relay(
        "r_keep_parent",
        {
            "conversation_id": "c_keep",
            "parent_request_id": "r_keep",
            "parent_response_id": "rc_keep",
        },
        base_dir=tmp_path,
    )

    partial_payload = [None, ["c_keep", "r_bad"], None, None, [["rc_bad", ["Partial"], None, None, None, None, None, None, [2]]], None, None, None, "r_bad"]
    partial_raw = ")]}'\n\n80\n" + json.dumps([["wrb.fr", None, json.dumps(partial_payload)]]) + "\n"
    monkeypatch.setattr(
        web_relay_client,
        "_stream_generate_http_callback",
        lambda **_kw: ("200", partial_raw, web_relay_client.decode_stream_generate_items(partial_raw), True, "", False),
    )

    res = web_relay_client.stream_gemini_turn(
        prompt="fail me", model="fast", relay_id="r_keep_parent", timeout=30, base_dir=tmp_path
    )
    assert res["ok"] is False
    assert res["status"] == "timed_out"
    saved = web_relay_store.load_relay("r_keep_parent", base_dir=tmp_path)
    assert saved["parent_response_id"] == "rc_keep"


def test_run_stream_with_disconnect_retry_backoff_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    """_run_stream_with_disconnect_retry retries with exponential backoff and respects cancel_event."""
    waits: list[float] = []
    monkeypatch.setattr(web_relay_client.time, "sleep", lambda s: waits.append(s))

    attempts = {"n": 0}

    def _flaky_stream(**_kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            return ("000", "", [], False, "curl: (52) Empty reply from server", False)
        return ("200", "ok", [{"text": "done"}], False, "", False)

    res = web_relay_client._run_stream_with_disconnect_retry(
        _flaky_stream,
        url="https://example.invalid",
        headers=[],
        body="{}",
        timeout_fn=lambda: 30,
        rem_fn=lambda _m=0: 30,
    )
    assert res[0] == "200"
    assert attempts["n"] == 3
    assert waits == [0.35, 0.7]

    cancel_ev = threading.Event()
    cancel_ev.set()
    cancel_attempts = {"n": 0}

    def _cancelled_stream(**_kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        cancel_attempts["n"] += 1
        return ("000", "", [], False, "curl: (52) Empty reply from server", False)

    res_c = web_relay_client._run_stream_with_disconnect_retry(
        _cancelled_stream,
        url="https://example.invalid",
        headers=[],
        body="{}",
        timeout_fn=lambda: 30,
        rem_fn=lambda _m=0: 30,
        cancel_event=cancel_ev,
    )
    assert cancel_attempts["n"] == 1
    assert res_c[0] == "000"


def test_cdp_circuit_breaker_opens_and_recovers_via_half_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scoped CDP circuit breaker opens after threshold hard failures, isolates accounts, and probes in half-open."""
    web_relay_client._reset_cdp_backoff(base_dir=tmp_path)
    try:
        # Non-hard statuses ('busy', 'waiting_login') must not increment hard failure count.
        web_relay_client._record_cdp_outcome(tmp_path, "acct_a", ok=False, hard_failure=False, error="busy", now=100.0)
        assert web_relay_client._cdp_circuit_state(tmp_path, "acct_a", now=100.0)[0] == "closed"

        # 3 consecutive hard failures trip circuit for acct_a, while acct_b stays closed.
        web_relay_client._record_cdp_outcome(tmp_path, "acct_a", ok=False, hard_failure=True, error="err1", now=100.0)
        web_relay_client._record_cdp_outcome(tmp_path, "acct_a", ok=False, hard_failure=True, error="err2", now=105.0)
        assert web_relay_client._cdp_circuit_state(tmp_path, "acct_a", now=105.0)[0] == "closed"
        delay = web_relay_client._record_cdp_outcome(tmp_path, "acct_a", ok=False, hard_failure=True, error="err3", now=110.0)
        assert delay == 8.0
        st_a, rem_a = web_relay_client._cdp_circuit_state(tmp_path, "acct_a", now=111.0)
        assert st_a == "open"
        assert rem_a > 0.0
        assert web_relay_client._cdp_circuit_state(tmp_path, "acct_b", now=111.0)[0] == "closed"

        # While open, both precheck and recovery short-circuit without invoking CDP.
        cdp_calls = {"n": 0}

        def _should_not_run(**_kw: Any) -> dict[str, Any]:
            cdp_calls["n"] += 1
            return {"triggered": True, "status": "logged_in", "logged_in": True}

        monkeypatch.setattr(web_relay_cdp, "maybe_refresh_cdp_before_use", _should_not_run)
        monkeypatch.setattr(web_relay_client.time, "monotonic", lambda: 111.0)
        pre = web_relay_client._maybe_precheck_cdp_with_backoff(
            account_id="acct_a", base_dir=tmp_path, max_uses=1, timeout=30
        )
        rec = web_relay_client._recover_cdp_session_with_backoff(
            account_id="acct_a", base_dir=tmp_path, rem_fn=lambda _m=0: 30
        )
        assert pre["status"] == "circuit_open"
        assert rec["status"] == "circuit_open"
        assert cdp_calls["n"] == 0

        # After cooldown expires -> half_open allows 1 probe attempt and closes on success.
        monkeypatch.setattr(web_relay_client.time, "monotonic", lambda: 120.0)
        assert web_relay_client._cdp_circuit_state(tmp_path, "acct_a", now=120.0)[0] == "half_open"
        rec_probe = web_relay_client._recover_cdp_session_with_backoff(
            account_id="acct_a", base_dir=tmp_path, rem_fn=lambda _m=0: 30
        )
        assert rec_probe["logged_in"] is True
        assert cdp_calls["n"] == 1
        assert web_relay_client._cdp_circuit_state(tmp_path, "acct_a", now=120.0)[0] == "closed"
    finally:
        web_relay_client._reset_cdp_backoff(base_dir=tmp_path)


def test_mid_stream_disconnect_with_partial_items_and_noise_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-stream curl disconnect with partial items must not mark ok=True, and unparsed noise with curl err retries."""
    attempts = {"n": 0}
    monkeypatch.setattr(web_relay_client.time, "sleep", lambda _s: None)

    def _noisy_then_ok(**_kw: Any) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return ("000", ")]}'\n", [], False, "curl: (18) transfer closed with outstanding read data remaining", False)
        return ("200", "ok", [{"text": "done"}], False, "", False)

    res_retry = web_relay_client._run_stream_with_disconnect_retry(
        _noisy_then_ok,
        url="https://example.invalid",
        headers=[],
        body="{}",
        timeout_fn=lambda: 30,
        rem_fn=lambda _m=0: 30,
    )
    assert attempts["n"] == 2
    assert res_retry[0] == "200"

    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    web_relay_store.save_state(
        {"logged_in": True, "bl": "boq_1", "f_sid": "123", "snlm0e": "at_1", "gql_sub_unavailable": True},
        base_dir=tmp_path,
    )
    partial_payload = [None, ["c_1", "r_1"], None, None, [["rc_1", ["Partial"], None, None, None, None, None, None, [2]]], None, None, None, "r_1"]
    partial_raw = ")]}'\n\n80\n" + json.dumps([["wrb.fr", None, json.dumps(partial_payload)]]) + "\n"
    monkeypatch.setattr(
        web_relay_client,
        "_stream_generate_http_callback",
        lambda **_kw: (
            "200",
            partial_raw,
            web_relay_client.decode_stream_generate_items(partial_raw),
            False,
            "curl: (56) Recv failure: Connection reset by peer",
            False,
        ),
    )
    res_turn = web_relay_client.stream_gemini_turn(
        prompt="test mid-stream drop",
        model="fast",
        relay_id="r_mid_drop",
        timeout=30,
        base_dir=tmp_path,
        _allow_canned_fallback=False,
    )
    assert res_turn["ok"] is False


def test_wait_for_task_collab_managed_terminal_failure_and_relay_lock_isolation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """collab_managed holds only completed pre-collab_done, never terminal failures; relay_turn_lock isolates per relay_id and honors timeout."""
    import threading

    # 1) Terminal failure on collab_managed task must not be masked as running
    t_fail = web_relay_store.create_task(prompt="fail", relay_id="r_fail", collab_managed=True, base_dir=tmp_path)
    web_relay_store.update_task(
        t_fail["task_id"],
        {"status": "failed", "errors": [{"message": "boom"}]},
        base_dir=tmp_path,
    )
    out_fail = web_relay_client.wait_for_task(t_fail["task_id"], wait_seconds=0.2, base_dir=tmp_path)
    assert out_fail is not None
    assert out_fail["status"] == "failed"

    # 2) Completed collab_managed task before collab_done=True stays masked as running without COMPLETED phase
    t_ok = web_relay_store.create_task(prompt="ok", relay_id="r_ok", collab_managed=True, base_dir=tmp_path)
    web_relay_store.update_task(
        t_ok["task_id"],
        {"status": "completed", "phases": ["STREAMING", "COMPLETED"], "display_text": "NEEDS_CONTEXT: a.py", "text": "NEEDS_CONTEXT: a.py"},
        base_dir=tmp_path,
    )
    out_mid = web_relay_client.wait_for_task(t_ok["task_id"], wait_seconds=0.0, base_dir=tmp_path)
    assert out_mid is not None
    assert out_mid["status"] == "running"
    assert "COMPLETED" not in (out_mid.get("phases") or [])
    assert out_mid["display_text"] == ""

    # 3) Per-relay_id lock isolation: holding r_alpha does not block r_beta, while same r_alpha times out cleanly
    r_alpha_held = threading.Event()
    release_alpha = threading.Event()
    beta_acquired = threading.Event()
    alpha_timed_out = threading.Event()

    def _hold_alpha() -> None:
        with web_relay_store.relay_turn_lock("r_alpha", tmp_path, timeout_sec=5.0):
            r_alpha_held.set()
            release_alpha.wait(timeout=5.0)

    t = threading.Thread(target=_hold_alpha, daemon=True)
    t.start()
    assert r_alpha_held.wait(timeout=2.0)
    try:
        with web_relay_store.relay_turn_lock("r_beta", tmp_path, timeout_sec=0.3):
            beta_acquired.set()
        assert beta_acquired.is_set()

        try:
            with web_relay_store.relay_turn_lock("r_alpha", tmp_path, timeout_sec=0.2):
                pass
        except TimeoutError:
            alpha_timed_out.set()
        assert alpha_timed_out.is_set()
    finally:
        release_alpha.set()
        t.join(timeout=2.0)

    # 4) file_flock closes fd if _lock_fd raises
    closed_fds: list[int] = []
    orig_close = web_relay_store.os.close

    def _spy_close(fd: int) -> None:
        closed_fds.append(fd)
        orig_close(fd)

    monkeypatch.setattr(web_relay_store.os, "close", _spy_close)
    monkeypatch.setattr(web_relay_store, "_lock_fd", lambda _fd, timeout_sec=15.0: (_ for _ in ()).throw(OSError("busy")))
    try:
        with web_relay_store.file_flock(tmp_path / "leak.lock", timeout_sec=0.2):
            pass
    except OSError:
        pass
    assert len(closed_fds) == 1


def test_reap_orphaned_preserves_live_owner_pid_and_recovers_completed_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symptom 1: never kill a task owned by another live PID, and recover valid text if owner died."""
    t_live = web_relay_store.create_task(prompt="live", base_dir=tmp_path)
    t_done_txt = web_relay_store.create_task(prompt="answered", base_dir=tmp_path)
    t_empty = web_relay_store.create_task(prompt="empty", base_dir=tmp_path)

    # Simulate another live process owning t_live
    web_relay_store.update_task(t_live["task_id"], {"owner_pid": 999991}, base_dir=tmp_path)
    # Simulate dead owner process for t_done_txt that already flushed Gemini's answer
    web_relay_store.update_task(
        t_done_txt["task_id"],
        {"owner_pid": 999992, "display_text": "Gemini answered cleanly", "text": "Gemini answered cleanly"},
        base_dir=tmp_path,
    )
    # Simulate dead owner process for t_empty with no answer
    web_relay_store.update_task(t_empty["task_id"], {"owner_pid": 999993}, base_dir=tmp_path)

    monkeypatch.setattr(web_relay_store, "_is_pid_alive", lambda pid: int(pid) == 999991)

    reaped = web_relay_store.reap_orphaned_running_tasks(max_age_seconds=0.0, base_dir=tmp_path)
    assert reaped == 2

    live_rec = web_relay_store.load_task(t_live["task_id"], base_dir=tmp_path)
    assert live_rec is not None and live_rec["status"] == "running"

    rec_done = web_relay_store.load_task(t_done_txt["task_id"], base_dir=tmp_path)
    assert rec_done is not None
    assert rec_done["status"] == "completed"
    assert rec_done["display_text"] == "Gemini answered cleanly"
    assert rec_done.get("recovered_from_orphan") is True

    rec_empty = web_relay_store.load_task(t_empty["task_id"], base_dir=tmp_path)
    assert rec_empty is not None and rec_empty["status"] == "failed"


def test_atomic_write_and_wait_until_terminal_tolerate_transient_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symptom 4: atomic replace retries PermissionError, and _wait_until_terminal survives transient partial JSON."""
    from frostbyte import smart_router

    target = tmp_path / "atomic.json"
    orig_replace = web_relay_store.os.replace
    replace_calls = {"n": 0}

    def _flaky_replace(src: Any, dst: Any) -> None:
        replace_calls["n"] += 1
        if replace_calls["n"] <= 2:
            raise PermissionError("WinError 32 sharing violation")
        orig_replace(src, dst)

    monkeypatch.setattr(web_relay_store.os, "replace", _flaky_replace)
    web_relay_store._atomic_write_text(target, '{"ok": true}\n')
    assert replace_calls["n"] == 3
    assert web_relay_store._read_json_unlocked(target) == {"ok": True}

    # Transient None from load_task while task file exists on disk must not abort _wait_until_terminal
    t = web_relay_store.create_task(prompt="poll", base_dir=tmp_path)
    tid = t["task_id"]
    orig_load = web_relay_store.load_task
    load_calls = {"n": 0}

    def _flaky_load(task_id: str, base_dir: Path | str | None = None) -> dict[str, Any] | None:
        load_calls["n"] += 1
        if load_calls["n"] == 1:
            return None  # simulates transient half-written/locked read
        if load_calls["n"] == 2:
            return {"task_id": task_id, "status": "completed", "display_text": "final answer"}
        return orig_load(task_id, base_dir=base_dir)

    monkeypatch.setattr(web_relay_store, "load_task", _flaky_load)
    res = smart_router._wait_until_terminal(tid, timeout_s=5, base_dir=tmp_path)
    assert res is not None
    assert res["status"] == "completed"
    assert res["display_text"] == "final answer"


def test_wait_for_task_skips_redundant_reads_and_survives_partial_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Target 3: unchanged stat skips redundant load_task; >3 half-written JSON reads do not abort."""
    from frostbyte import smart_router

    t = web_relay_store.create_task(prompt="stat-cache", base_dir=tmp_path)
    tid = t["task_id"]
    orig_load = web_relay_store.load_task
    load_calls = {"n": 0}

    def _counting_load(task_id: str, base_dir: Path | str | None = None) -> dict[str, Any] | None:
        load_calls["n"] += 1
        return orig_load(task_id, base_dir=base_dir)

    monkeypatch.setattr(web_relay_store, "load_task", _counting_load)
    polled = web_relay_client.wait_for_task(tid, wait_seconds=0.45, base_dir=tmp_path)
    assert polled is not None and polled["status"] == "running"
    assert load_calls["n"] == 1

    # Simulate 5 consecutive half-written JSON reads before completion
    tpath = web_relay_store.tasks_dir_path(tmp_path) / f"{tid}.json"
    tpath.write_text('{"task_id":', encoding="utf-8")
    partial_calls = {"n": 0}

    def _partial_then_done(task_id: str, base_dir: Path | str | None = None) -> dict[str, Any] | None:
        partial_calls["n"] += 1
        if partial_calls["n"] <= 5:
            return None
        return {"task_id": task_id, "status": "completed", "display_text": "ok"}

    monkeypatch.setattr(web_relay_store, "load_task", _partial_then_done)
    res = smart_router._wait_until_terminal(tid, timeout_s=5, base_dir=tmp_path)
    assert res is not None
    assert res["status"] == "completed"
    assert res["display_text"] == "ok"
