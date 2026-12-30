"""Regression tests for BYOM gateway integration; no provider I/O or credentials."""
from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from frostbyte.byom.config import BYOMConfig, BYOMModelConfig, BYOMProviderConfig
from frostbyte.byom.gateway import BYOM_USER_AGENT, _build_upstream_request, make_byom_handler
from frostbyte.byom.optimizer import BYOMOptimizationResult
from frostbyte.byom.replay_cache import ReplayCache
from frostbyte.byom.router import CircuitBreaker, ResolvedTarget


class Response(io.BytesIO):
    def __init__(self, raw, content_type="application/json"):
        super().__init__(raw)
        self.headers = {"Content-Type": content_type}


def invoke(tmp_path, *, dialect="openai-responses", response=None, stream=False, breaker=None, request=None):
    req = request if request is not None else {"contents": [{"role": "user", "parts": [{"text": "Hello"}]}]}
    raw = json.dumps(req).encode()
    p = BYOMProviderConfig(id="p", name="P", dialect=dialect, base_url="https://provider.invalid", models=[BYOMModelConfig(id="m")])
    cfg = BYOMConfig(enabled=True, providers=[p])
    opt = BYOMOptimizationResult(request=req, raw_bytes=len(raw), wire_bytes=len(raw), messages=1)
    released = []
    state = SimpleNamespace(current_config=lambda: cfg, breaker=breaker or CircuitBreaker(), optimizer=SimpleNamespace(optimize=lambda *a, **k: opt), replay_cache=ReplayCache(), mitm_dir=tmp_path, _limiter=SimpleNamespace(acquire=lambda: (True, ""), release=lambda: released.append(True)))
    handler = object.__new__(make_byom_handler(state))
    handler.path = "/v1beta/models/p/m:" + ("streamGenerateContent" if stream else "generateContent")
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile, handler.wfile = io.BytesIO(raw), io.BytesIO()
    results, statuses = [], []
    handler._send_json = lambda status, body: results.append((status, body))
    handler.send_response = lambda status: statuses.append(status)
    handler.send_header = lambda *args: None
    handler.end_headers = lambda: None
    response = response if response is not None else Response(b'{}')
    with patch("frostbyte.byom.gateway.open_provider_request", return_value=response) as opener:
        handler.do_POST()
    return results, statuses, handler.wfile.getvalue(), opener.call_count, released


def test_standard_responses_json_answer_preserved(tmp_path):
    data = {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "REAL ANSWER"}]}], "usage": {"input_tokens": 10, "output_tokens": 2}}
    results, _, _, calls, released = invoke(tmp_path, response=Response(json.dumps(data).encode()))
    assert results[0][0] == 200 and calls == 1 and released == [True]
    assert results[0][1]["candidates"][0]["content"]["parts"] == [{"text": "REAL ANSWER"}]


def test_missing_usage_never_fabricated_as_provider_tokens(tmp_path):
    data = {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}
    invoke(tmp_path, response=Response(json.dumps(data).encode()))
    record = json.loads((tmp_path / "usage.jsonl").read_text().splitlines()[-1])
    assert record["usage_source"] == "unavailable"
    assert record["optimization_limitations"] == []
    assert record["optimization_errors"] == []
    assert record["prompt_tokens"] == 0 and record["estimated_prompt_tokens"] > 0
    assert record["upstream_req_bytes"] > 0
    attempt = json.loads((tmp_path / "byom_attempts.jsonl").read_text().splitlines()[-1])
    assert attempt["request_id"] == record["request_id"]
    assert attempt["attempt_id"] == record["attempt_id"]


def test_placeholder_zero_usage_marked_provider_zero_with_estimates(tmp_path):
    data = {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}], "usage": {"input_tokens": 0, "output_tokens": 0}}
    invoke(tmp_path, response=Response(json.dumps(data).encode()))
    record = json.loads((tmp_path / "usage.jsonl").read_text().splitlines()[-1])
    assert record["usage_source"] == "provider_zero" and record["prompt_tokens"] == 0
    assert record["estimated_prompt_tokens"] > 0 and record["estimated_output_tokens"] > 0


def test_openai_chat_sse_all_zero_usage_marked_provider_zero(tmp_path):
    events = [
        {"id": "c1", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "hello world"}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"id": "c1", "choices": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}},
    ]
    wire = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"
    invoke(tmp_path, dialect="openai-compatible", stream=True, response=Response(wire, "text/event-stream"))
    record = json.loads((tmp_path / "usage.jsonl").read_text().splitlines()[-1])
    assert record["status_code"] == 200
    assert record["usage_source"] == "provider_zero"
    assert record["prompt_tokens"] == 0 and record["cached_tokens"] == 0 and record["output_tokens"] == 0
    assert record["estimated_prompt_tokens"] > 0 and record["estimated_output_tokens"] > 0


def test_anthropic_sse_without_usage_marked_unavailable(tmp_path):
    events = [
        {"type": "message_start", "message": {"id": "m1", "role": "assistant"}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        {"type": "message_stop"},
    ]
    wire = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)
    invoke(tmp_path, dialect="anthropic-messages", stream=True, response=Response(wire, "text/event-stream"))
    record = json.loads((tmp_path / "usage.jsonl").read_text().splitlines()[-1])
    assert record["status_code"] == 200
    assert record["usage_source"] == "unavailable"
    assert record["prompt_tokens"] == 0 and record["estimated_prompt_tokens"] > 0


def test_single_target_open_circuit_never_calls_provider(tmp_path):
    breaker = CircuitBreaker(failure_threshold=1)
    breaker.record_failure("p/m")
    results, _, _, calls, released = invoke(tmp_path, breaker=breaker)
    assert results[0][0] == 503 and calls == 0 and released == [True]


@pytest.mark.parametrize("bad", [b'{}', b'not json', b'[]'])
def test_invalid_unary_never_returns_success(tmp_path, bad):
    results, _, _, calls, _ = invoke(tmp_path, response=Response(bad))
    assert results[0][0] == 502 and calls == 1


def test_stream_failure_after_text_sends_error_not_stop(tmp_path):
    events = [{"type": "response.output_text.delta", "delta": "partial"}, {"type": "response.failed", "response": {"status": "failed", "error": {"message": "overloaded"}}}]
    wire = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)
    results, statuses, body, calls, released = invoke(tmp_path, stream=True, response=Response(wire, "text/event-stream"))
    assert results == [] and statuses == [200] and calls == 1 and released == [True]
    assert b'"error"' in body and b'"finishReason":"STOP"' not in body
    record = json.loads((tmp_path / "usage.jsonl").read_text().splitlines()[-1])
    assert record["status_code"] == 503


def test_stream_failure_before_output_returns_bad_gateway(tmp_path):
    wire = b'data: {"type":"response.failed","response":{"status":"failed"}}\n\n'
    results, statuses, body, calls, _ = invoke(tmp_path, stream=True, response=Response(wire, "text/event-stream"))
    assert results[0][0] == 502 and statuses == [] and body == b"" and calls == 1


@pytest.mark.parametrize("req", [{"contents": {}}, {"contents": ["bad"]}, {"contents": [{"parts": [None]}]}, {"contents": [{"parts": []}], "generationConfig": "bad"}])
def test_malformed_request_rejected_before_provider(tmp_path, req):
    results, _, _, calls, released = invoke(tmp_path, request=req)
    assert results[0][0] == 400 and calls == 0 and released == []


def test_upstream_request_sets_default_user_agent_and_respects_override():
    req = {"contents": [{"role": "user", "parts": [{"text": "Hello"}]}]}
    model = BYOMModelConfig(id="deepseek/deepseek-v4.1-flash")
    provider = BYOMProviderConfig(id="cmc", name="CMC", dialect="openai-compatible", base_url="https://api.example.com/v1", api_key="sk-test", models=[model])
    target = ResolvedTarget(provider=provider, model=model, skip_cache=True, reason="direct")
    _, headers, _ = _build_upstream_request(target, req, stream=False, cfg=BYOMConfig(providers=[provider]), replay_cache=ReplayCache())
    assert headers["User-Agent"] == BYOM_USER_AGENT

    custom_provider = BYOMProviderConfig(
        id="cmc",
        name="CMC",
        dialect="openai-compatible",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        custom_headers={"User-Agent": "CustomClient/2.0"},
        models=[model],
    )
    custom_target = ResolvedTarget(provider=custom_provider, model=model, skip_cache=True, reason="direct")
    _, custom_headers, _ = _build_upstream_request(custom_target, req, stream=False, cfg=BYOMConfig(providers=[custom_provider]), replay_cache=ReplayCache())
    assert custom_headers["User-Agent"] == "CustomClient/2.0"


def test_sse_overloaded_error_retries_with_retry_after_and_recovers(tmp_path):
    err_wire = (
        b'event: response.created\ndata: {"type":"response.created","response":{"status":"in_progress"}}\n\n'
        b'event: error\ndata: {"type":"error","error":{"message":"Our servers are currently overloaded. Please try again later.","type":"service_unavailable_error","code":"server_is_overloaded","headers":{"retry-after":"6","retry-after-ms":"6000"}}}\n\n'
    )
    ok_wire = (
        b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"RECOVERED"}\n\n'
        b'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"RECOVERED"}]}],"usage":{"input_tokens":12,"output_tokens":3}}}\n\n'
    )
    req = {"contents": [{"role": "user", "parts": [{"text": "Hello"}]}]}
    raw = json.dumps(req).encode()
    p = BYOMProviderConfig(id="p", name="P", dialect="openai-responses", base_url="https://provider.invalid", models=[BYOMModelConfig(id="m")])
    cfg = BYOMConfig(enabled=True, providers=[p])
    opt = BYOMOptimizationResult(request=req, raw_bytes=len(raw), wire_bytes=len(raw), messages=1)
    state = SimpleNamespace(
        current_config=lambda: cfg,
        breaker=CircuitBreaker(),
        optimizer=SimpleNamespace(optimize=lambda *a, **k: opt),
        replay_cache=ReplayCache(),
        mitm_dir=tmp_path,
        _limiter=SimpleNamespace(acquire=lambda: (True, ""), release=lambda: None),
    )
    handler = object.__new__(make_byom_handler(state))
    handler.path = "/v1beta/models/p/m:streamGenerateContent"
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile, handler.wfile = io.BytesIO(raw), io.BytesIO()
    results, statuses, sleeps = [], [], []
    handler._send_json = lambda status, body: results.append((status, body))
    handler.send_response = lambda status: statuses.append(status)
    handler.send_header = lambda *args: None
    handler.end_headers = lambda: None
    responses = [Response(err_wire, "text/event-stream"), Response(ok_wire, "text/event-stream")]
    with patch("frostbyte.byom.gateway.open_provider_request", side_effect=responses) as opener, \
         patch("frostbyte.byom.gateway.time.sleep", side_effect=lambda s: sleeps.append(s)):
        handler.do_POST()
    assert opener.call_count == 2
    assert sleeps == [6.0]
    assert statuses == [200] and results == []
    assert b"RECOVERED" in handler.wfile.getvalue()


def test_sse_overloaded_exhausted_returns_503_real_message_without_breaker_lockout(tmp_path):
    err_wire = (
        b'event: error\ndata: {"type":"error","error":{"message":"Our servers are currently overloaded. Please try again later.","type":"service_unavailable_error","code":"server_is_overloaded","headers":{"retry-after":"6"}}}\n\n'
    )
    req = {"contents": [{"role": "user", "parts": [{"text": "Hello"}]}]}
    raw = json.dumps(req).encode()
    p = BYOMProviderConfig(id="p", name="P", dialect="openai-responses", base_url="https://provider.invalid", models=[BYOMModelConfig(id="m")])
    cfg = BYOMConfig(enabled=True, providers=[p])
    opt = BYOMOptimizationResult(request=req, raw_bytes=len(raw), wire_bytes=len(raw), messages=1)
    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=30.0)
    state = SimpleNamespace(
        current_config=lambda: cfg,
        breaker=breaker,
        optimizer=SimpleNamespace(optimize=lambda *a, **k: opt),
        replay_cache=ReplayCache(),
        mitm_dir=tmp_path,
        _limiter=SimpleNamespace(acquire=lambda: (True, ""), release=lambda: None),
    )
    handler = object.__new__(make_byom_handler(state))
    handler.path = "/v1beta/models/p/m:streamGenerateContent"
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile, handler.wfile = io.BytesIO(raw), io.BytesIO()
    results = []
    handler._send_json = lambda status, body: results.append((status, body))
    handler.send_response = lambda status: None
    handler.send_header = lambda *args: None
    handler.end_headers = lambda: None
    responses = [Response(err_wire, "text/event-stream") for _ in range(3)]
    with patch("frostbyte.byom.gateway.open_provider_request", side_effect=responses) as opener, \
         patch("frostbyte.byom.gateway.time.sleep"):
        handler.do_POST()
    assert opener.call_count == 3
    assert len(results) == 1
    status, body = results[0]
    assert status == 503
    msg = body["error"]["message"]
    assert "server_is_overloaded" in msg and "overloaded" in msg.lower()
    assert "UpstreamProtocolError" not in msg
    assert not breaker.is_open("p/m")
    err_rec = json.loads((tmp_path / "byom_errors.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert err_rec["status_code"] == 503


def test_sse_overloaded_triggers_configured_fallback_target(tmp_path):
    from frostbyte.byom.config import BYOMRoutingConfig

    err_wire = b'event: error\ndata: {"type":"error","error":{"message":"Our servers are currently overloaded.","type":"service_unavailable_error","code":"server_is_overloaded"}}\n\n'
    ok_wire = (
        b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"FALLBACK_OK"}\n\n'
        b'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"FALLBACK_OK"}]}],"usage":{"input_tokens":5,"output_tokens":2}}}\n\n'
    )
    req = {"contents": [{"role": "user", "parts": [{"text": "Hello"}]}]}
    raw = json.dumps(req).encode()
    p = BYOMProviderConfig(
        id="p", name="P", dialect="openai-responses", base_url="https://provider.invalid",
        models=[BYOMModelConfig(id="m1"), BYOMModelConfig(id="m2")],
    )
    cfg = BYOMConfig(
        enabled=True,
        providers=[p],
        routing=BYOMRoutingConfig(fallback_order=["p/m2"], fallback_on_statuses=[503]),
    )
    opt = BYOMOptimizationResult(request=req, raw_bytes=len(raw), wire_bytes=len(raw), messages=1)
    state = SimpleNamespace(
        current_config=lambda: cfg,
        breaker=CircuitBreaker(),
        optimizer=SimpleNamespace(optimize=lambda *a, **k: opt),
        replay_cache=ReplayCache(),
        mitm_dir=tmp_path,
        _limiter=SimpleNamespace(acquire=lambda: (True, ""), release=lambda: None),
    )
    handler = object.__new__(make_byom_handler(state))
    handler.path = "/v1beta/models/p/m1:streamGenerateContent"
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile, handler.wfile = io.BytesIO(raw), io.BytesIO()
    statuses = []
    handler._send_json = lambda status, body: None
    handler.send_response = lambda status: statuses.append(status)
    handler.send_header = lambda *args: None
    handler.end_headers = lambda: None
    responses = [Response(err_wire, "text/event-stream"), Response(ok_wire, "text/event-stream")]
    with patch("frostbyte.byom.gateway.open_provider_request", side_effect=responses) as opener:
        handler.do_POST()
    assert opener.call_count == 2
    assert statuses == [200]
    assert b"FALLBACK_OK" in handler.wfile.getvalue()


def test_helper_header_propagates_is_helper_to_optimizer(tmp_path):
    seen_is_helper = []
    req = {"contents": [{"role": "user", "parts": [{"text": "Hello"}]}]}
    raw = json.dumps(req).encode()
    p = BYOMProviderConfig(id="p", name="P", dialect="openai-responses", base_url="https://provider.invalid", models=[BYOMModelConfig(id="m")])
    cfg = BYOMConfig(enabled=True, providers=[p])
    opt = BYOMOptimizationResult(request=req, raw_bytes=len(raw), wire_bytes=len(raw), messages=1)

    def fake_opt(r, *, target, is_helper=False):
        seen_is_helper.append(is_helper)
        return opt

    state = SimpleNamespace(
        current_config=lambda: cfg,
        breaker=CircuitBreaker(),
        optimizer=SimpleNamespace(optimize=fake_opt),
        replay_cache=ReplayCache(),
        mitm_dir=tmp_path,
        _limiter=SimpleNamespace(acquire=lambda: (True, ""), release=lambda: None),
    )
    handler = object.__new__(make_byom_handler(state))
    handler.path = "/v1beta/models/p/m:generateContent"
    handler.headers = {"Content-Length": str(len(raw)), "X-FrostByte-Helper": "1"}
    handler.rfile, handler.wfile = io.BytesIO(raw), io.BytesIO()
    handler._send_json = lambda status, body: None
    data = {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}]}
    with patch("frostbyte.byom.gateway.open_provider_request", return_value=Response(json.dumps(data).encode())):
        handler.do_POST()
    assert seen_is_helper == [True]
