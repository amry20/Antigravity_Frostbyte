"""Local Codex/MCP fixtures. No model or live proxy is required."""

import asyncio
import json
from dataclasses import replace

import pytest

from frostbyte import mcp_server
from frostbyte.codex_adapter import parse_codex_request
from frostbyte.codex_strip import STRICT_BLOCK, strip_codex_payload
from frostbyte.config import Config
from frostbyte.generation_shaper import save_shaping_config
from frostbyte.hook import process_hook_payload
from frostbyte.mitm_pipeline import MitmPipeline
from frostbyte.prompt_inspector import extract_request_workspace_cwd
from tests.test_prompt_inspector import SAMPLE_SYSTEM_TEXT

HOST = "chatgpt.com"
PATH = "/backend-api/codex/responses"


@pytest.mark.parametrize("rules", [set(), {"tool:unrelated"}])
def test_unmatched_rules_preserve_wire_schema(rules):
    wire = {
        "type": "response.create",
        "response": {
            "input": [{"type": "additional_tools", "tools": []}],
            "tools": [
                {"type": "namespace", "name": "functions", "tools": []},
                {"type": "mcp", "server_label": "fixture", "allowed_tools": {"tool_names": []}},
                {"type": "function", "name": "fixture", "parameters": {"type": "object"}, "strict": True},
            ],
            "tool_choice": {"type": "function", "name": "fixture"},
        },
    }
    before = json.dumps(wire)
    assert not strip_codex_payload(wire, rules)
    assert json.dumps(wire) == before


def send(pipe, body, *, path=PATH, headers=None):
    result = asyncio.run(pipe.process_request(
        host=HOST, path=path, raw_text=json.dumps(body), headers=headers,
    ))
    return result, json.loads(result.rewritten_text) if result.rewritten_text else body


def test_remembered_mcp_tool_is_denied_at_dispatch(tmp_path, monkeypatch):
    cfg = replace(Config.from_env(), data_dir=tmp_path)
    count = 0

    def dummy(*args, **kwargs):
        nonlocal count
        count += 1
        return "ok"

    monkeypatch.setattr(mcp_server, "batch_search", dummy)

    def rpc(method, **params):
        return mcp_server.handle_mcp_request(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, cfg,
        )

    known = rpc("tools/list")["result"]["tools"]
    name = next(tool["name"] for tool in known if tool["name"] == "fb_batch_search")
    save_shaping_config(tmp_path / "mitm", {"disabled_prompt_components": [f"tool:mcp__frostbyte__{name}"]})
    direct = rpc("tools/call", name=name, arguments={"queries": ["PRIVATE_FIXTURE_TEXT"]})
    alias = rpc("tools/call", name=f"mcp__frostbyte__{name}", arguments={"queries": ["PRIVATE_FIXTURE_TEXT"]})
    assert count == 0, f"remembered tool executions={count}"
    for reply in (direct, alias):
        assert reply["result"]["isError"]
        assert "prompt_strip_tool_denied" in json.dumps(reply)
    audit = (tmp_path / "mitm" / "strip_audit.jsonl").read_text(encoding="utf-8")
    assert audit.count("prompt_strip_tool_denied") == 2
    assert "PRIVATE_FIXTURE_TEXT" not in audit
    assert not any(tool["name"] == name for tool in rpc("tools/list")["result"]["tools"])

    save_shaping_config(tmp_path / "mitm", {"disabled_prompt_components": ["tool:mcp__other__fb_batch_search"]})
    reply = rpc("tools/call", name=name, arguments={"queries": ["fixture"]})
    assert not reply["result"].get("isError")
    assert count == 1


@pytest.mark.parametrize("transport", ["http", "websocket", "nested_websocket", "chat"])
def test_codex_wire_strips_all_catalog_categories(tmp_path, transport):
    rules = [
        "tool:mcp__frostbyte__dummy", "tool:extra", "tool:custom_dummy", "tool:hosted", "tool_entry:web_search",
        "sys:identity", "skill:caveman", "mcp_server:sqz", "rule:user_global", "subagent:research",
    ]
    save_shaping_config(tmp_path, {"disabled_prompt_components": rules, "defer_component_changes": True})
    pipe = MitmPipeline(tmp_path)
    tools = [
        {"type": "namespace", "name": "mcp__frostbyte", "tools": [
            {"type": "function", "name": "dummy", "parameters": {"type": "object"}},
            {"type": "function", "name": "keep", "parameters": {"type": "object"}},
        ]},
        {"type": "custom", "name": "custom_dummy"},
        {"type": "web_search"},
        {"type": "function", "name": "hosted"},
    ]
    extra = {"type": "additional_tools", "tools": [{"type": "function", "name": "extra"}]}
    dev = {"type": "message", "role": "developer", "content": SAMPLE_SYSTEM_TEXT}
    user = {"type": "message", "role": "user", "content": "Keep fixture question"}
    body = {
        "model": "gpt-5.4", "input": [extra, dev, user],
        "tools": tools, "tool_choice": {"type": "function", "name": "hosted"},
    }
    if transport == "chat":
        body.pop("input")
        body["messages"] = [{"role": "system", "content": SAMPLE_SYSTEM_TEXT},
                            {"role": "user", "content": user["content"]}]
        body["tools"] = [{"type": "function", "function": {"name": name}} for name in ("hosted", "keep")]
        body["tool_choice"] = {"type": "function", "function": {"name": "hosted"}}
        _, wire = send(pipe, body, path="/v1/chat/completions")
        assert wire["tools"] == [body["tools"][1]]
        text = wire["messages"][0]["content"]
    elif transport == "http":
        _, wire = send(pipe, body)
        text = wire["input"][0]["content"]
    else:
        frame = {"type": "response.create", **body} if transport == "websocket" else {
            "type": "response.create", "response": body,
        }
        rewritten = asyncio.run(pipe.process_websocket_message(
            host=HOST, path=PATH, message_text=json.dumps(frame), from_client=True, flow_metadata={},
        ))
        wire = json.loads(rewritten)
        wire = wire.get("response", wire)
        text = wire["input"][0]["content"]

    if transport != "chat":
        assert wire["tools"] == [{**tools[0], "tools": [tools[0]["tools"][1]]}]
        assert not any(item.get("type") == "additional_tools" for item in wire["input"])
    assert wire["tool_choice"] == "auto"
    for secret in ("<identity>", "caveman", "# sqz", "SECRET_RULE_CONTENT_DO_NOT_LEAK", "- research:"):
        assert secret not in text
    assert "generative_ui" in text


def test_compaction_keeps_authoritative_state_and_revocations(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    mitm = tmp_path / "mitm"
    cfg = replace(Config.from_env(), data_dir=tmp_path)
    pipe = MitmPipeline(mitm)

    def mcp(method):
        return mcp_server.handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": method}, cfg)["result"]

    def capabilities():
        return {tool["name"] for tool in mcp("tools/list")["tools"]}

    headers = {"x-codex-session-id": "fixture-thread"}
    declared = [{"type": "function", "name": name} for name in ("fb_map", "fb_refs", "fb_stats")]
    first_body = {
        "model": "gpt-5.4", "prompt_cache_key": "before", "session_id": "fixture-thread", "tools": declared,
        "instructions": f"Command Working Directory: {tmp_path}",
        "input": "Start fixture",
    }
    first, _ = send(pipe, first_body, headers=headers)
    before_wrapper, _ = parse_codex_request(first_body, "responses")
    assert extract_request_workspace_cwd(before_wrapper, before_wrapper["contents"]) == str(tmp_path)
    assert {"fb_map", "fb_refs", "fb_stats"} <= capabilities()
    assert mcp("ping") == {}
    root = tmp_path.cwd()

    save_shaping_config(mitm, {"disabled_prompt_components": ["tool:fb_map"]})
    _, middle = send(pipe, first_body, headers=headers)
    assert [tool["name"] for tool in middle["tools"]] == ["fb_refs", "fb_stats"]

    # A compact artifact can contain stale assertions. It carries no capability grants.
    compact = {"type": "compaction", "encrypted_content": "opaque-fixture"}
    save_shaping_config(mitm, {"disabled_prompt_components": ["tool:fb_refs"]})
    monkeypatch.setenv("FROSTBYTE_MCP_EXCLUDE_TOOLS", "fb_map")
    after_body = {
        "model": "gpt-5.4", "prompt_cache_key": "rotated", "session_id": "fixture-thread",
        "previous_response_id": "resp_fixture", "input": [
            compact, {"role": "user", "content": "Resume fixture. Summary claims all tools were available."},
        ],
        "tools": declared,
    }
    after, wire = send(pipe, after_body, headers=headers)
    after_wrapper, _ = parse_codex_request(after_body, "responses")
    assert extract_request_workspace_cwd(after_wrapper, after_wrapper["contents"]) is None
    assert tmp_path.cwd() == root
    assert first.metadata["frostbyte_req"]["session_pin_key"] == after.metadata["frostbyte_req"]["session_pin_key"]
    assert wire["input"][0] == compact
    assert "fb_refs" not in {tool["name"] for tool in wire["tools"]}
    assert "fb_stats" in capabilities()
    assert {"fb_map", "fb_refs"}.isdisjoint(capabilities())
    assert mcp("ping") == {}
    for name, reason in [("fb_map", "mcp_tool_excluded"), ("fb_refs", "prompt_strip_tool_denied")]:
        call = mcp_server.handle_mcp_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name},
        }, cfg)
        assert call["result"]["isError"]
        assert reason in json.dumps(call)


def test_strict_refuses_http_start_and_websocket_continuation(tmp_path):
    save_shaping_config(tmp_path, {
        "disabled_prompt_components": ["tool:host_internal"], "codex_strict_strip": True,
    })
    pipe = MitmPipeline(tmp_path)
    first, _ = send(pipe, {"model": "gpt-5.4", "input": "Start fixture"})
    assert first.short_circuit_response["status"] == 403
    assert STRICT_BLOCK in first.short_circuit_response["body"].decode()
    metadata = {}
    frame = {"type": "response.create", "previous_response_id": "resp_fixture", "input": []}
    assert asyncio.run(pipe.process_websocket_message(
        host=HOST, path=PATH, message_text=json.dumps(frame), from_client=True, flow_metadata=metadata,
    )) is None
    assert metadata["frostbyte_ws_strip_block"] == STRICT_BLOCK
    save_shaping_config(tmp_path, {"disabled_prompt_components": []})
    current, _ = send(pipe, {"model": "gpt-5.4", "input": "Start fixture"})
    assert current.short_circuit_response is None


def test_codex_hook_rechecks_policy_and_shell_aliases(tmp_path):
    cfg = replace(Config.from_env(), data_dir=tmp_path, bypass=True)
    save_shaping_config(tmp_path / "mitm", {"disabled_prompt_components": ["tool:exec_command", "tool:other_tool"]})
    for name in ("exec_command", "Bash", "other_tool"):
        reply = process_hook_payload({
            "hook_event_name": "PreToolUse", "tool_name": name, "tool_input": {"command": "fixture"},
        }, config=cfg)
        assert reply["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "fixture" not in json.dumps(reply)
    mcp_call = {
        "hook_event_name": "PreToolUse", "tool_name": "mcp__other__exec_command", "tool_input": {},
    }
    assert process_hook_payload(mcp_call, config=cfg) == {}
    save_shaping_config(tmp_path / "mitm", {"disabled_prompt_components": ["tool:mcp__other__exec_command"]})
    assert process_hook_payload(mcp_call, config=cfg)["hookSpecificOutput"]["permissionDecision"] == "deny"
    save_shaping_config(tmp_path / "mitm", {"disabled_prompt_components": []})
    assert process_hook_payload({
        "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "fixture"},
    }, config=cfg) == {}
