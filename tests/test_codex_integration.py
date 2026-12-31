"""Tests for unified 1-project OpenAI Codex support (MITM adapter, hooks, installer)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from frostbyte.codex_adapter import (
    detect_codex_protocol,
    extract_openai_usage,
    parse_codex_request,
    serialize_codex_request,
)
from frostbyte.config import Config
from frostbyte.hook import handle_hook_stdin, handle_session_start, process_hook_payload
from frostbyte.mitm_pipeline import MitmPipeline
from frostbyte.plugin_installer import install_codex_integration, validate_codex_integration
from frostbyte.usage_collector import SSEUsageCollector


def test_codex_responses_lossless_roundtrip_and_reasoning_preserved() -> None:
    raw_args = '{\n  "cmd": "git status"\n}'
    body = {
        "model": "gpt-5.4",
        "instructions": "You are Codex.",
        "store": False,
        "tools": [
            {"type": "web_search"},
            {
                "type": "function",
                "name": "exec_command",
                "description": "Run a shell command.",
                "strict": True,
                "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
            },
        ],
        "input": [
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Follow AGENTS.md"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Check status"}]},
            {
                "type": "reasoning",
                "id": "rs_123",
                "summary": [{"type": "summary_text", "text": "Need to run git status"}],
                "encrypted_content": "gAAAA_encrypted_blob",
            },
            {"type": "function_call", "call_id": "call_1", "name": "exec_command", "arguments": raw_args},
            {"type": "function_call_output", "call_id": "call_1", "output": "On branch main"},
        ],
    }

    proto = detect_codex_protocol("api.openai.com", "/v1/responses", body)
    assert proto == "responses"
    wrapper, meta = parse_codex_request(body, proto)
    assert len(wrapper["contents"]) == 5
    rebuilt = serialize_codex_request(wrapper, meta)
    assert rebuilt == body
    assert rebuilt["input"][3]["arguments"] == raw_args
    assert rebuilt["input"][2]["encrypted_content"] == "gAAAA_encrypted_blob"


def test_codex_mitm_pipeline_externalizes_large_output_and_streams_usage(tmp_path: Path) -> None:
    pipeline = MitmPipeline(mitm_dir=tmp_path / "mitm")
    pipeline.externalize_large_responses = True
    huge_log = ("INFO line ok\n" * 3000) + "ERROR: connection refused at port 8082\n"
    body = {
        "model": "gpt-5.4",
        "instructions": "Be concise.",
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Inspect logs"}]},
            {"type": "function_call", "call_id": "call_log", "name": "exec_command", "arguments": '{"cmd":"cat app.log"}'},
            {"type": "function_call_output", "call_id": "call_log", "output": huge_log},
        ],
    }

    outcome = asyncio.run(
        pipeline.process_request(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=json.dumps(body),
        )
    )
    assert outcome.rewritten_text is not None
    rewritten = json.loads(outcome.rewritten_text)
    new_out = rewritten["input"][2]["output"]
    assert "[frostbyte: archived in ContextStore" in new_out
    assert len(new_out) < len(huge_log) // 2

    # Simulate SSE response with cached_tokens + reasoning_tokens
    collector = pipeline.should_stream_response(
        outcome.metadata.get("frostbyte_req"),
        {"content-type": "text/event-stream"},
    )
    assert collector is not None
    sse_chunk = (
        'data: {"type":"response.output_item.added","item":{"type":"function_call","name":"exec_command"}}\n\n'
        'data: {"type":"response.completed","response":{"id":"resp_http","status":"completed","model":"gpt-5.4",'
        '"usage":{"input_tokens":4000,"input_tokens_details":{"cached_tokens":3200},'
        '"output_tokens":250,"output_tokens_details":{"reasoning_tokens":80},"total_tokens":4250}}}\n\n'
    ).encode("utf-8")
    assert collector.feed(sse_chunk) == sse_chunk

    resp_outcome = pipeline.process_response(
        host="chatgpt.com",
        path="/backend-api/codex/responses",
        status_code=200,
        headers={"content-type": "text/event-stream"},
        metadata={**outcome.metadata, "frostbyte_sse": collector},
    )
    assert resp_outcome.usage_entry is not None
    assert resp_outcome.usage_entry["prompt_tokens"] == 4000
    assert resp_outcome.usage_entry["cached_tokens"] == 3200
    assert resp_outcome.usage_entry["codex_response_id"] == "resp_http"
    assert resp_outcome.usage_entry["transport"] == "http"
    assert resp_outcome.usage_entry["wire_rewritten"] is True
    assert resp_outcome.usage_entry["wire_req_bytes"] < resp_outcome.usage_entry["req_bytes"]
    assert resp_outcome.usage_entry["thoughts_tokens"] == 80
    assert resp_outcome.usage_entry["candidates_tokens"] == 170
    assert resp_outcome.usage_entry["has_function_call"] is True


def test_codex_websocket_interception_rewrites_and_records_usage(tmp_path: Path) -> None:
    pipeline = MitmPipeline(mitm_dir=tmp_path / "mitm")
    pipeline.externalize_large_responses = True
    huge_out = "x" * 36000
    ws_req = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "Code fast.",
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "run"}]},
            {"type": "function_call", "call_id": "c1", "name": "exec_command", "arguments": '{"cmd":"ls"}'},
            {"type": "function_call_output", "call_id": "c1", "output": huge_out},
        ],
    }
    flow_meta: dict = {}
    rewritten_ws = asyncio.run(
        pipeline.process_websocket_message(
            host="api.openai.com",
            path="/v1/responses",
            message_text=json.dumps(ws_req),
            from_client=True,
            flow_metadata=flow_meta,
        )
    )
    assert rewritten_ws is not None
    parsed = json.loads(rewritten_ws)
    assert parsed["type"] == "response.create"
    assert "[frostbyte: archived in ContextStore" in parsed["input"][2]["output"]

    ws_done = {
        "type": "response.completed",
        "response": {
            "id": "resp_websocket",
            "status": "completed",
            "model": "gpt-5.4",
            "usage": {
                "input_tokens": 1200,
                "input_tokens_details": {"cached_tokens": 900},
                "output_tokens": 100,
                "total_tokens": 1300,
            },
        },
    }
    asyncio.run(
        pipeline.process_websocket_message(
            host="api.openai.com",
            path="/v1/responses",
            message_text=json.dumps(ws_done),
            from_client=False,
            flow_metadata=flow_meta,
        )
    )
    usage_lines = (tmp_path / "mitm" / "usage.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(usage_lines) == 1
    row = json.loads(usage_lines[0])
    assert row["cached_tokens"] == 900
    assert row["codex_response_id"] == "resp_websocket"
    assert row["model"] == "gpt-5.4"
    assert row["transport"] == "websocket"
    assert row["wire_rewritten"] is True
    assert row["wire_req_bytes"] < row["req_bytes"]


def test_codex_chat_completions_usage_and_roundtrip() -> None:
    body = {
        "model": "gpt-5.4",
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Hi"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "tc1", "type": "function", "function": {"name": "read", "arguments": '{"path":"a.py"}'}}
                ],
            },
            {"role": "tool", "tool_call_id": "tc1", "name": "read", "content": "print(1)"},
        ],
    }
    proto = detect_codex_protocol("api.openai.com", "/v1/chat/completions", body)
    assert proto == "chat_completions"
    wrapper, meta = parse_codex_request(body, proto)
    assert serialize_codex_request(wrapper, meta) == body

    u = extract_openai_usage({
        "model": "gpt-5.4",
        "choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1"}]}}],
        "usage": {
            "prompt_tokens": 500,
            "prompt_tokens_details": {"cached_tokens": 400},
            "completion_tokens": 50,
            "completion_tokens_details": {"reasoning_tokens": 10},
            "total_tokens": 550,
        },
    })
    assert u is not None
    assert u["prompt_tokens"] == 500
    assert u["cached_tokens"] == 400
    assert u["thoughts_tokens"] == 10
    assert u["candidates_tokens"] == 40
    assert u["has_function_call"] is True


def test_codex_hooks_session_start_and_pre_tool_use(tmp_path: Path) -> None:
    cfg = Config(data_dir=tmp_path / "data")

    ss_resp = handle_session_start(
        {"hook_event_name": "SessionStart", "session_id": "codex_sess_01", "cwd": str(ROOT)},
        config=cfg,
    )
    assert "hookSpecificOutput" in ss_resp
    assert ss_resp["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "FrostByte Tool Policy" in ss_resp["hookSpecificOutput"]["additionalContext"]

    deny_resp = process_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "codex_sess_01",
            "cwd": str(tmp_path),
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /"},
        },
        config=cfg,
    )
    assert deny_resp["hookSpecificOutput"]["permissionDecision"] == "deny"

    self_host_resp = process_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "codex_sess_01",
            "cwd": str(ROOT),
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /"},
        },
        config=cfg,
    )
    assert self_host_resp == {}, "self-host FrostByte workspace must not be denied by its own guards"

    allow_rewrite = json.loads(
        handle_hook_stdin(
            json.dumps({
                "hook_event_name": "PreToolUse",
                "session_id": "codex_sess_01",
                "cwd": str(ROOT),
                "tool_name": "Bash",
                "tool_input": {"command": "python -m pytest -q", "timeout": 1000},
            }),
            config=cfg,
        )
    )
    hso = allow_rewrite["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "exec" in hso["updatedInput"]["command"]
    assert hso["updatedInput"]["timeout"] == 1000

    mcp_result = process_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "codex_sess_01",
            "cwd": str(tmp_path),
            "tool_name": "mcp__frostbyte__fb_execute",
            "tool_input": {"language": "shell", "code": "rm -rf /"},
        },
        config=cfg,
    )
    assert mcp_result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_codex_patch_invalidates_changed_paths(tmp_path, monkeypatch) -> None:
    invalidated = []
    monkeypatch.setattr("frostbyte.hook._invalidate_session_reads", lambda cfg, sid, path: invalidated.append(path))
    patch = "*** Begin Patch\n*** Update File: old.txt\n*** Move to: new.txt\n@@\n-old\n+new\n*** End Patch"
    result = process_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "codex_patch",
            "cwd": str(tmp_path),
            "tool_name": "apply_patch",
            "tool_input": {"command": patch},
        },
        config=Config(data_dir=tmp_path / "data"),
    )
    assert result == {}
    assert invalidated == [str(tmp_path / "old.txt"), str(tmp_path / "new.txt")]


def test_codex_installer_preserves_existing_config_and_validates(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    agents_home = tmp_path / ".agents"
    codex_home.mkdir()

    # Pre-existing user settings that MUST survive installation
    (codex_home / "config.toml").write_text(
        'model = "gpt-5.4"\n\n[windows]\nsandbox = "elevated"\n\n[features]\nfast_mode = true\n',
        encoding="utf-8",
    )
    (codex_home / "AGENTS.md").write_text("# My Custom Codex Rules\nKeep tests fast.\n", encoding="utf-8")
    (codex_home / "hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "echo hi"}]}]}}),
        encoding="utf-8",
    )

    install_codex_integration(
        source_root=ROOT,
        codex_home=codex_home,
        agents_home=agents_home,
        python_executable="C:/Python311/python.exe",
    )
    hooks_path = codex_home / "hooks.json"
    previous = json.loads(hooks_path.read_text(encoding="utf-8"))
    previous_group = previous["hooks"]["PreToolUse"][-1]
    previous_group["matcher"] = "Bash"
    legacy_entry = (codex_home / "plugins/frostbyte/scripts/hook_entry.py").as_posix()
    previous_group["hooks"][0]["command"] = f'"C:/Python311/python.exe" "{legacy_entry}"'
    user_hook = {"type": "command", "command": "python custom/hook_entry.py"}
    previous_group["hooks"].append(user_hook)
    hooks_path.write_text(json.dumps(previous), encoding="utf-8")

    # Upgrade a Bash-only install that shares a matcher with a user hook.
    install_codex_integration(
        source_root=ROOT,
        codex_home=codex_home,
        agents_home=agents_home,
        python_executable="C:/Python311/python.exe",
    )

    assert validate_codex_integration(codex_home, agents_home=agents_home) == []

    parsed_toml = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert parsed_toml["model"] == "gpt-5.4"
    assert parsed_toml["windows"]["sandbox"] == "elevated"
    assert parsed_toml["features"]["fast_mode"] is True
    assert parsed_toml["features"]["hooks"] is True
    assert parsed_toml["mcp_servers"]["frostbyte"]["args"][1] == "mcp"
    assert parsed_toml["plugins"]["frostbyte@local"]["enabled"] is True

    agents_txt = (codex_home / "AGENTS.md").read_text(encoding="utf-8")
    assert "# My Custom Codex Rules" in agents_txt
    assert agents_txt.count("<!-- FROSTBYTE:BEGIN -->") == 1

    hooks_data = json.loads((codex_home / "hooks.json").read_text(encoding="utf-8"))
    groups = hooks_data["hooks"]["PreToolUse"]
    assert len(groups) == 3
    assert groups[1] == {"matcher": "Bash", "hooks": [user_hook]}
    matcher = groups[2]["matcher"]
    assert all(re.fullmatch(matcher, name) for name in ("Bash", "apply_patch", "mcp__frostbyte__fb_map"))
    assert re.fullmatch(matcher, "mcp__other__fb_map")
    assert len(hooks_data["hooks"]["SessionStart"]) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows hook shell")
def test_codex_installed_hooks_run_in_powershell(tmp_path: Path) -> None:
    powershell = shutil.which("powershell.exe")
    assert powershell is not None
    paths = install_codex_integration(
        source_root=ROOT,
        codex_home=tmp_path / "Codex's hooks",
        agents_home=tmp_path / ".agents",
    )
    hooks = json.loads(paths["hooks_path"].read_text(encoding="utf-8"))["hooks"]
    for event, fields in (
        ("SessionStart", {"source": "startup"}),
        ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "python -m pytest -q"}}),
    ):
        command = hooks[event][-1]["hooks"][0]["command"]
        result = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", command],
            input=json.dumps({
                "hook_event_name": event,
                "session_id": "test-installed-codex-hook",
                "cwd": str(tmp_path),
                **fields,
            }),
            capture_output=True,
            encoding="utf-8",
            env={**os.environ, "FROSTBYTE_DATA_DIR": str(tmp_path / "data")},
            check=True,
            timeout=15,
        )
        payload = json.loads(result.stdout)
        assert payload["hookSpecificOutput"]["hookEventName"] == event
