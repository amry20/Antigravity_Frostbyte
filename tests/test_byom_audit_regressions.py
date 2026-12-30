"""Offline positive regressions for audit findings (no external requests)."""
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import urllib.request
import urllib.error

import pytest
from frostbyte.byom.config import BYOMConfig, BYOMProviderConfig, BYOMModelConfig, validate_codex_base_url, validate_provider_base_url
from frostbyte.byom.chatgpt_auth import ChatGPTAccount, ChatGPTAuthManager
from frostbyte.byom.translators import UpstreamProtocolError, normalize_json_schema
from frostbyte.byom.translators.anthropic import gemini_to_anthropic_messages, iter_anthropic_sse_to_gemini
from frostbyte.byom.translators.openai_chat import gemini_to_openai_chat, iter_openai_sse_to_gemini
from frostbyte.byom.translators.openai_responses import gemini_to_openai_responses, iter_openai_responses_sse_to_gemini
from frostbyte.byom.transport import _RejectRedirects

FNS = [gemini_to_openai_chat, gemini_to_openai_responses, gemini_to_anthropic_messages]
STREAMS = [iter_openai_sse_to_gemini, iter_openai_responses_sse_to_gemini, iter_anthropic_sse_to_gemini]

def request():
    return {"contents": [{"role": "user", "parts": [{"text": "Explain this"}]}]}

def translate(fn, req):
    p = BYOMProviderConfig(id="p", name="P", dialect="openai-compatible", base_url="https://provider.invalid", models=[BYOMModelConfig(id="m", supports_images=True)])
    return fn(req, provider=p, model=p.models[0], stream=False)

def sse(*events):
    return [b"data: " + json.dumps(e).encode() + b"\n\n" for e in events]

@pytest.mark.parametrize("fn", FNS)
@pytest.mark.parametrize("mode", ["NONE", "ANY"])
def test_tool_choice_enforced(fn, mode):
    req = request()
    req["tools"] = [{"functionDeclarations": [{"name": "run", "parameters": {"type": "object"}}, {"name": "other"}]}]
    req["toolConfig"] = {"functionCallingConfig": {"mode": mode, "allowedFunctionNames": ["run"]}}
    out = translate(fn, req)
    if mode == "NONE":
        assert out.get("tool_choice") == "none" or not out.get("tools")
    else:
        assert out["tool_choice"] in ("required", {"type": "any"})
        assert len(out["tools"]) == 1

@pytest.mark.parametrize("fn", FNS)
def test_media_rejected_instead_of_lost(fn):
    req = request()
    req["contents"][0]["parts"] = [{"inlineData": {"mimeType": "video/mp4", "data": "YWJj"}}]
    with pytest.raises(ValueError): translate(fn, req)

@pytest.mark.parametrize("fn", FNS)
def test_https_image_translated(fn):
    req = request()
    req["contents"][0]["parts"] = [{"fileData": {"mimeType": "image/png", "fileUri": "https://images.invalid/a.png"}}]
    assert "https://images.invalid/a.png" in json.dumps(translate(fn, req))

@pytest.mark.parametrize("fn", FNS)
def test_structured_output_mapped_or_rejected(fn):
    req = request()
    req["generationConfig"] = {"responseMimeType": "application/json"}
    if fn is gemini_to_anthropic_messages:
        with pytest.raises(ValueError): translate(fn, req)
    else:
        out = translate(fn, req)
        assert out.get("response_format") == {"type": "json_object"} or out.get("text") == {"format": {"type": "json_object"}}

@pytest.mark.parametrize("fn", STREAMS)
@pytest.mark.parametrize("wire", [[], [b"data: {bad}\n\n"], sse({"error": {"message": "failed"}})])
def test_error_or_truncated_stream_not_success(fn, wire):
    with pytest.raises(UpstreamProtocolError): list(fn(wire, model_version="m"))

def test_truncated_tool_args_never_executable():
    wire = sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c", "function": {"name": "run", "arguments": '{"unfinished":'}}]}, "finish_reason": "tool_calls"}]})
    with pytest.raises(UpstreamProtocolError): list(iter_openai_sse_to_gemini(wire))

def test_schema_data_names_and_nullable_preserved():
    raw = {"type": "OBJECT", "properties": {"type": {"type": "STRING", "nullable": True}, "default": {"type": "OBJECT", "default": {"type": "OBJECT", "nullable": True}}}, "$defs": {"foo": {"type": "string"}}}
    out = normalize_json_schema(raw)
    assert out["properties"]["type"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    assert out["properties"]["default"]["default"] == raw["properties"]["default"]["default"]
    assert out["$defs"] == raw["$defs"]

@pytest.mark.parametrize("url", ["https://evil.invalid", "https://evil.invalid/chatgpt.com/backend-api/codex", "https://chatgpt.com.evil.invalid/backend-api/codex", "http://127.0.0.1", "https://chatgpt.com/backend-api/codex/../other"])
def test_codex_destination_bound(url):
    with pytest.raises(ValueError): validate_codex_base_url(url)

@pytest.mark.parametrize("url", ["https://user:secret@example.com", "https://example.com?x=1", "https://example.com#fragment", "https://example.com\\@evil.invalid"])
def test_provider_ambiguous_urls_rejected(url):
    with pytest.raises(ValueError): validate_provider_base_url(url)

def test_redirects_never_forward_body_or_secret():
    req = urllib.request.Request("https://provider.invalid/v1", data=b"private", headers={"Authorization": "Bearer dummy"})
    with pytest.raises(urllib.error.HTTPError): _RejectRedirects().redirect_request(req, None, 307, "redirect", {}, "https://other.invalid")

def test_refresh_single_flight_across_instances(tmp_path):
    a, b = ChatGPTAuthManager(tmp_path), ChatGPTAuthManager(tmp_path)
    a.save_account(ChatGPTAccount(id="dummy", access_token="old", refresh_token="refresh", expires_at_ms=1))
    with patch("frostbyte.byom.chatgpt_auth._discover_oidc_endpoints", return_value=("https://auth.openai.com/oauth/authorize", "https://auth.openai.com/oauth/token")), patch("frostbyte.byom.chatgpt_auth._post_form_json", return_value={"access_token": "new", "refresh_token": "rotated", "expires_in": 3600}) as post:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda m: m.get_valid_token(), [a, b]))
    assert post.call_count == 1 and [r[0] for r in results] == ["new", "new"]


def test_account_store_retries_transient_windows_replace(tmp_path, monkeypatch):
    import os

    from frostbyte.byom import chatgpt_auth

    manager = ChatGPTAuthManager(tmp_path)
    account = ChatGPTAccount(id="dummy", access_token="initial")
    manager.save_account(account)
    replace = os.replace
    attempts = 0

    def busy_once(src, dst):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            error = PermissionError("file temporarily opened for reading")
            error.winerror = 5
            raise error
        return replace(src, dst)

    with monkeypatch.context() as patcher:
        patcher.setattr(chatgpt_auth.os, "replace", busy_once)
        account.access_token = "updated"
        manager.save_account(account)

    assert attempts == 2
    assert manager.load_account().access_token == "updated"
    assert not list(tmp_path.glob(".byom_cgpt_*.tmp"))
