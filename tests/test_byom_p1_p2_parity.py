"""Comprehensive tests for BYOM P1 & P2 parity with agy-byom."""
from __future__ import annotations

import json
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from frostbyte.byom import BYOM_LOCAL_API_KEY
from frostbyte.byom.chatgpt_auth import (
    ChatGPTAccount,
    ChatGPTAuthManager,
    sync_chatgpt_provider_models,
)
from frostbyte.byom.config import (
    BYOMConfig,
    BYOMModelConfig,
    BYOMProviderConfig,
    BYOMRoutingConfig,
    PROVIDER_PRESETS,
    apply_opencode_go_headers,
    estimate_model_cost_usd,
    load_byom_config,
    save_byom_config,
    validate_proxy_url,
)
from frostbyte.byom.gateway import (
    BYOMGatewayState,
    create_byom_server,
    fetch_provider_models,
    make_byom_handler,
)
from frostbyte.byom.ide_sync import apply_sync, get_sync_status, remove_sync
from frostbyte.byom.translators.openai_responses import (
    gemini_to_openai_responses,
    openai_responses_to_gemini_unary,
)
from frostbyte.byom.transport import open_provider_request, should_bypass_proxy
from frostbyte.cli import main as cli_main
from frostbyte.config import Config
from frostbyte.mcp_server import handle_mcp_request


def test_chatgpt_pool_legacy_migration_and_modes(tmp_path: Path) -> None:
    mgr = ChatGPTAuthManager(tmp_path)
    legacy = {
        "id": "chatgpt-codex-legacy",
        "email": "a@example.com",
        "chatgpt_account_id": "acc-a",
        "access_token": "tok-a",
        "refresh_token": "ref-a",
        "expires_at_ms": int((time.time() + 3600) * 1000),
    }
    mgr.store_path.write_text(json.dumps(legacy), encoding="utf-8")
    assert len(mgr.list_accounts()) == 1
    assert mgr.load_account().id == "chatgpt-codex-legacy"

    acc_b = ChatGPTAccount(
        id="chatgpt-codex-b",
        email="b@example.com",
        chatgpt_account_id="acc-b",
        access_token="tok-b",
        refresh_token="ref-b",
        expires_at_ms=int((time.time() + 3600) * 1000),
    )
    mgr.save_account(acc_b)
    assert [a.id for a in mgr.list_accounts()] == ["chatgpt-codex-legacy", "chatgpt-codex-b"]

    s1 = mgr.select_account(session_key="sess-1")
    s2 = mgr.select_account(session_key="sess-1")
    assert s1 is not None and s2 is not None
    assert s1.id == "chatgpt-codex-legacy"
    assert s2.id == "chatgpt-codex-legacy"

    mgr.mark_account_cooldown("chatgpt-codex-legacy", duration_sec=120, reason="http_429")
    assert mgr.is_account_pool_cooldown() is True
    s3 = mgr.select_account(session_key="sess-1")
    assert s3 is not None and s3.id == "chatgpt-codex-b"

    assert mgr.reset_account_cooldown("chatgpt-codex-legacy") == 1
    assert mgr.set_pool_mode("round_robin") == "round_robin"
    rr1 = mgr.select_account()
    rr2 = mgr.select_account()
    assert {rr1.id, rr2.id} == {"chatgpt-codex-legacy", "chatgpt-codex-b"}

    reordered = mgr.reorder_accounts(["chatgpt-codex-b", "chatgpt-codex-legacy"])
    assert reordered == ["chatgpt-codex-b", "chatgpt-codex-legacy"]
    assert mgr.set_account_enabled("chatgpt-codex-b", False) is True
    st = mgr.status()
    assert st["account_count"] == 2
    assert st["available_count"] == 1
    assert mgr.remove_account("chatgpt-codex-b") is True
    assert [a.id for a in mgr.list_accounts()] == ["chatgpt-codex-legacy"]


def test_gateway_codex_pool_failover_without_tripping_breaker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = ChatGPTAuthManager(tmp_path)
    now_ms = int((time.time() + 3600) * 1000)
    mgr.save_account(ChatGPTAccount(
        id="acc-1", email="one@example.com", chatgpt_account_id="cgpt-1",
        access_token="tok-1", expires_at_ms=now_ms,
    ))
    mgr.save_account(ChatGPTAccount(
        id="acc-2", email="two@example.com", chatgpt_account_id="cgpt-2",
        access_token="tok-2", expires_at_ms=now_ms,
    ))

    cfg = BYOMConfig(
        enabled=True,
        providers=[
            BYOMProviderConfig(
                id="chatgpt",
                name="ChatGPT Codex",
                dialect="openai-responses",
                base_url="https://chatgpt.com/backend-api/codex",
                auth_mode="chatgpt-codex",
                models=[BYOMModelConfig(id="gpt-5.3-codex", fast=True)],
            )
        ],
    )
    save_byom_config(cfg, tmp_path)

    seen_tokens: list[str] = []

    class _FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body
            self.status = 200
            self.headers = {"Content-Type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            for line in self._body.splitlines(keepends=True):
                yield line

        def read(self, n: int = -1) -> bytes:
            return self._body

    def _fake_open(req: urllib.request.Request, **kwargs: Any):
        auth = req.get_header("Authorization") or ""
        seen_tokens.append(auth)
        if auth == "Bearer tok-1":
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {"Retry-After": "30"}, None
            )
        sse = (
            'event: response.completed\n'
            'data: {"type":"response.completed","response":{"id":"resp_1","status":"completed",'
            '"service_tier":"priority","output":[{"type":"message","content":[{"type":"output_text","text":"hi"}]}],'
            '"usage":{"input_tokens":100,"output_tokens":20}}}\n\n'
        ).encode("utf-8")
        return _FakeResp(sse)

    monkeypatch.setattr("frostbyte.byom.gateway.open_provider_request", _fake_open)

    state = BYOMGatewayState(mitm_dir=tmp_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_byom_handler(state))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        req_body = json.dumps({"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1beta/models/chatgpt/gpt-5.3-codex:generateContent",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
        assert doc["candidates"][0]["content"]["parts"][0]["text"] == "hi"
        assert seen_tokens == ["Bearer tok-1", "Bearer tok-2"]
        assert state.breaker.allow("chatgpt/gpt-5.3-codex")[0] is True
        acc1 = mgr.load_account("acc-1")
        assert acc1 is not None and acc1.is_in_cooldown() is True
        rows = [json.loads(l) for l in (tmp_path / "usage.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        assert rows[-1]["account_id"] == "acc-2"
        assert rows[-1]["service_tier"] == "priority"
        assert len(rows[-1]["fallback_chain"]) == 2
        assert rows[-1]["fallback_chain"][0]["account_id"] == "acc-1"
        assert rows[-1]["fallback_chain"][0]["status_code"] == 429
    finally:
        srv.shutdown()
        srv.server_close()


def test_chatgpt_fetch_models_unions_all_enabled_accounts_and_routes_plus_second_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = ChatGPTAuthManager(tmp_path)
    now_ms = int((time.time() + 3600) * 1000)
    # Priority #1 = Free account, Priority #2 = Plus account, Priority #3 = Disabled Pro account
    mgr.save_account(ChatGPTAccount(
        id="acc-free", email="free@example.com", chatgpt_account_id="cgpt-free",
        plan_type="free", access_token="tok-free", expires_at_ms=now_ms, enabled=True,
    ))
    mgr.save_account(ChatGPTAccount(
        id="acc-plus", email="plus@example.com", chatgpt_account_id="cgpt-plus",
        plan_type="plus", access_token="tok-plus", expires_at_ms=now_ms, enabled=True,
    ))
    mgr.save_account(ChatGPTAccount(
        id="acc-disabled", email="off@example.com", chatgpt_account_id="cgpt-off",
        plan_type="pro", access_token="tok-off", expires_at_ms=now_ms, enabled=False,
    ))

    called_tokens: list[str] = []

    class _JsonResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.status = 200
            self._raw = json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n: int = -1) -> bytes:
            return self._raw

    def _fake_models(req: urllib.request.Request, **kwargs: Any):
        auth = req.get_header("Authorization") or ""
        called_tokens.append(auth)
        if auth == "Bearer tok-free":
            return _JsonResp({
                "models": [
                    {
                        "slug": "gpt-5.2-mini",
                        "display_name": "GPT-5.2 Mini",
                        "context_window": 128000,
                        "supported_reasoning_levels": ["low", "medium"],
                    }
                ]
            })
        if auth == "Bearer tok-plus":
            return _JsonResp({
                "models": [
                    {
                        "slug": "gpt-5.2-mini",
                        "display_name": "GPT-5.2 Mini",
                        "context_window": 200000,
                        "supported_reasoning_levels": ["low", "medium", "high"],
                    },
                    {
                        "slug": "gpt-5.4-plus",
                        "display_name": "GPT-5.4 Plus",
                        "context_window": 256000,
                        "supported_reasoning_levels": ["medium", "high"],
                    },
                ]
            })
        raise AssertionError(f"Unexpected token fetched: {auth}")

    monkeypatch.setattr("frostbyte.byom.chatgpt_auth.open_provider_request", _fake_models)

    merged = mgr.fetch_models()
    assert called_tokens == ["Bearer tok-free", "Bearer tok-plus"]
    assert [m["id"] for m in merged] == ["gpt-5.2-mini", "gpt-5.4-plus"]
    # Shared model retains richer capabilities across accounts
    assert merged[0]["context_window"] == 200000
    assert merged[0]["thinking_efforts"] == ["low", "medium", "high"]

    prov = sync_chatgpt_provider_models(tmp_path, merged)
    assert [m.id for m in prov.models] == ["gpt-5.2-mini", "gpt-5.4-plus"]

    # Per-account supported_models persisted and exposed in status
    st = mgr.status()
    by_id = {a["id"]: a for a in st["accounts"]}
    assert by_id["acc-free"]["supported_models"] == ["gpt-5.2-mini"]
    assert by_id["acc-free"]["model_count"] == 1
    assert by_id["acc-plus"]["supported_models"] == ["gpt-5.2-mini", "gpt-5.4-plus"]
    assert by_id["acc-plus"]["model_count"] == 2

    # Preserved on re-save without supported_models (e.g. token refresh)
    mgr.save_account(ChatGPTAccount(
        id="acc-plus", email="plus@example.com", chatgpt_account_id="cgpt-plus",
        plan_type="plus", access_token="tok-plus-rotated", expires_at_ms=now_ms + 1000, enabled=True,
    ))
    assert mgr.load_account("acc-plus").supported_models == ["gpt-5.2-mini", "gpt-5.4-plus"]

    # Model-aware routing: shared model -> Priority #1 (free); Plus-only model -> Priority #2 (plus)
    s_shared = mgr.select_account(session_key="sess-mix", model="gpt-5.2-mini")
    assert s_shared is not None and s_shared.id == "acc-free"
    s_plus = mgr.select_account(session_key="sess-mix", model="gpt-5.4-plus")
    assert s_plus is not None and s_plus.id == "acc-plus"
    # Returning to shared model in same session still respects Priority #1
    s_shared_again = mgr.select_account(session_key="sess-mix", model="gpt-5.2-mini")
    assert s_shared_again is not None and s_shared_again.id == "acc-free"

    # When Plus is excluded, Plus-only model must NOT fall back to Free (which explicitly lacks it)
    assert mgr.has_available_account(exclude_ids={"acc-plus"}, model="gpt-5.4-plus") is False
    assert mgr.select_account(exclude_ids={"acc-plus"}, model="gpt-5.4-plus") is None

    # Reordering priority clears sticky sessions so new Priority #1 takes effect immediately
    mgr.reorder_accounts(["acc-plus", "acc-free", "acc-disabled"])
    s_after_reorder = mgr.select_account(session_key="sess-mix", model="gpt-5.2-mini")
    assert s_after_reorder is not None and s_after_reorder.id == "acc-plus"


def test_chatgpt_fetch_models_tolerates_single_account_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = ChatGPTAuthManager(tmp_path)
    now_ms = int((time.time() + 3600) * 1000)
    mgr.save_account(ChatGPTAccount(
        id="acc-bad", email="bad@example.com", chatgpt_account_id="cgpt-bad",
        access_token="tok-bad", expires_at_ms=now_ms,
    ))
    mgr.save_account(ChatGPTAccount(
        id="acc-good", email="good@example.com", chatgpt_account_id="cgpt-good",
        plan_type="plus", access_token="tok-good", expires_at_ms=now_ms,
    ))

    class _JsonResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.status = 200
            self._raw = json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n: int = -1) -> bytes:
            return self._raw

    import io

    def _fake_models(req: urllib.request.Request, **kwargs: Any):
        if (req.get_header("Authorization") or "") == "Bearer tok-bad":
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"forbidden"))
        return _JsonResp({"models": [{"slug": "gpt-5.4-plus", "display_name": "GPT-5.4 Plus"}]})

    monkeypatch.setattr("frostbyte.byom.chatgpt_auth.open_provider_request", _fake_models)
    models = mgr.fetch_models()
    assert [m["id"] for m in models] == ["gpt-5.4-plus"]
    assert mgr.load_account("acc-good").supported_models == ["gpt-5.4-plus"]


def test_gateway_codex_model_access_error_fails_over_without_cooling_down_priority1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    mgr = ChatGPTAuthManager(tmp_path)
    now_ms = int((time.time() + 3600) * 1000)
    # Neither account has supported_models populated yet (pre-fetch state)
    mgr.save_account(ChatGPTAccount(
        id="acc-free", email="free@example.com", chatgpt_account_id="cgpt-free",
        plan_type="free", access_token="tok-free", expires_at_ms=now_ms,
    ))
    mgr.save_account(ChatGPTAccount(
        id="acc-plus", email="plus@example.com", chatgpt_account_id="cgpt-plus",
        plan_type="plus", access_token="tok-plus", expires_at_ms=now_ms,
    ))

    cfg = BYOMConfig(
        enabled=True,
        providers=[
            BYOMProviderConfig(
                id="chatgpt",
                name="ChatGPT Codex",
                dialect="openai-responses",
                base_url="https://chatgpt.com/backend-api/codex",
                auth_mode="chatgpt-codex",
                models=[BYOMModelConfig(id="gpt-5.4-plus")],
            )
        ],
    )
    save_byom_config(cfg, tmp_path)

    seen_tokens: list[str] = []

    class _FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body
            self.status = 200
            self.headers = {"Content-Type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            for line in self._body.splitlines(keepends=True):
                yield line

        def read(self, n: int = -1) -> bytes:
            return self._body

    def _fake_open(req: urllib.request.Request, **kwargs: Any):
        auth = req.get_header("Authorization") or ""
        seen_tokens.append(auth)
        if auth == "Bearer tok-free":
            raise urllib.error.HTTPError(
                req.full_url,
                400,
                "Bad Request",
                {},
                io.BytesIO(b'{"detail":"The \'gpt-5.4-plus\' model is not supported when using Codex with a ChatGPT account."}'),
            )
        sse = (
            'event: response.completed\n'
            'data: {"type":"response.completed","response":{"id":"resp_plus","status":"completed",'
            '"output":[{"type":"message","content":[{"type":"output_text","text":"plus ok"}]}],'
            '"usage":{"input_tokens":50,"output_tokens":10}}}\n\n'
        ).encode("utf-8")
        return _FakeResp(sse)

    monkeypatch.setattr("frostbyte.byom.gateway.open_provider_request", _fake_open)

    state = BYOMGatewayState(mitm_dir=tmp_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_byom_handler(state))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        req_body = json.dumps({"contents": [{"role": "user", "parts": [{"text": "hello plus"}]}]}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1beta/models/chatgpt/gpt-5.4-plus:generateContent",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
        assert doc["candidates"][0]["content"]["parts"][0]["text"] == "plus ok"
        assert seen_tokens == ["Bearer tok-free", "Bearer tok-plus"]
        # Free account must NOT be placed into global cooldown for a model entitlement mismatch
        acc_free = mgr.load_account("acc-free")
        assert acc_free is not None and acc_free.is_in_cooldown() is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_byom_optimizer_does_not_deadlock_on_loopback_headshot_and_polish_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loopback BYOM helper calls (Head-Shot resolver / Prompt Polish) triggered from inside
    BYOMRequestOptimizer.optimize() must NEVER deadlock against self._lock or block concurrent sessions.
    """
    from frostbyte.byom.optimizer import BYOMRequestOptimizer
    from frostbyte.byom.router import ResolvedTarget
    from frostbyte.headshot import HeadshotPack

    mitm_dir = tmp_path / "mitm"
    ws = tmp_path / "ws"
    ws.mkdir()
    opt = BYOMRequestOptimizer(mitm_dir)

    prov = BYOMProviderConfig(
        id="chatgpt",
        name="ChatGPT Codex",
        dialect="openai-responses",
        base_url="https://chatgpt.com/backend-api/codex",
        auth_mode="chatgpt-codex",
        models=[BYOMModelConfig(id="gpt-6.1-terra"), BYOMModelConfig(id="gpt-6-luna")],
    )
    main_target = ResolvedTarget(provider=prov, model=prov.models[0])
    helper_target = ResolvedTarget(provider=prov, model=prov.models[1])

    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "off")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_BYOM_HEADSHOT", "1")

    nested_done = threading.Event()
    nested_err: list[BaseException] = []

    def _fake_build_headshot_pack(*args: Any, **kwargs: Any) -> HeadshotPack:
        # Simulate loopback POST to the local BYOM gateway on a second server thread
        def _loopback_worker() -> None:
            try:
                opt.optimize(
                    {"contents": [{"role": "user", "parts": [{"text": "resolver ping"}]}]},
                    target=helper_target,
                    is_helper=True,
                )
                nested_done.set()
            except BaseException as exc:
                nested_err.append(exc)

        t = threading.Thread(target=_loopback_worker, daemon=True)
        t.start()
        t.join(timeout=2.0)
        assert nested_done.is_set(), "Deadlock detected: loopback BYOM helper blocked on BYOMRequestOptimizer._lock"
        assert not nested_err
        return HeadshotPack(
            preread_summary="OK",
            rendered="[FrostByte Head-Shot Target Pack]\nOK",
            pack_hash="h1",
            source="tier2",
        )

    monkeypatch.setattr("frostbyte.headshot.build_headshot_pack", _fake_build_headshot_pack)

    req = {
        "systemInstruction": {"parts": [{"text": f"Workspace: {ws.as_posix()}"}]},
        "contents": [
            {"role": "user", "parts": [{"text": f"Active Workspaces:\n- {ws.as_posix()}\n<USER_REQUEST>\ncek bug lock\n</USER_REQUEST>"}]}
        ],
    }
    res = opt.optimize(req, target=main_target, is_helper=False)
    assert nested_done.is_set()
    assert res.headshot_injected is True


def test_byom_headshot_fallback_skips_when_pre_invocation_already_ran_or_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Antigravity PreInvocation already ran (even when Head-Shot chose skip),
    byom_fallback must NOT re-run build_headshot_pack(). Direct BYOM clients without
    PreInvocation still receive fallback normally.
    """
    from frostbyte.byom.optimizer import BYOMRequestOptimizer
    from frostbyte.byom.router import ResolvedTarget
    from frostbyte.headshot import HeadshotPack, append_headshot_event, normalize_prompt_hash

    mitm_dir = tmp_path / "mitm"
    ws = tmp_path / "ws"
    ws.mkdir()
    opt = BYOMRequestOptimizer(mitm_dir)

    prov = BYOMProviderConfig(
        id="chatgpt",
        name="ChatGPT Codex",
        dialect="openai-responses",
        base_url="https://chatgpt.com/backend-api/codex",
        auth_mode="chatgpt-codex",
        models=[BYOMModelConfig(id="gpt-6.1-terra")],
    )
    target = ResolvedTarget(provider=prov, model=prov.models[0])

    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "off")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_BYOM_HEADSHOT", "1")

    calls: list[str] = []

    def _spy_build(prompt: str, *args: Any, **kwargs: Any) -> HeadshotPack:
        calls.append(prompt)
        return HeadshotPack(
            preread_summary="Fallback",
            rendered="[FrostByte Head-Shot Target Pack]\nFallback",
            pack_hash="fb1",
            source="tier2",
        )

    monkeypatch.setattr("frostbyte.headshot.build_headshot_pack", _spy_build)

    # Case A: PreInvocation ran and skipped Head-Shot, injecting only Live Git State
    req_pre_skip_marker = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": f"Active Workspaces:\n- {ws.as_posix()}\n<USER_REQUEST>\nkamu tadi dapat bantuan headshot gak ?\n</USER_REQUEST>"},
                    {"text": "<SYSTEM_MESSAGE>\nThe following system message was injected by a PreInvocation hook:\n[FrostByte Live Git State | fb_sid=sid-a] clean\n</SYSTEM_MESSAGE>"},
                ],
            }
        ],
    }
    res_a = opt.optimize(req_pre_skip_marker, target=target, is_helper=False)
    assert res_a.headshot_injected is False
    assert calls == []

    # Case B: PreInvocation returned {} (no tail marker), but recorded pre_invocation skip event for (sid, prompt_hash)
    prompt_b = "pertanyaan ringan tanpa git"
    append_headshot_event(
        prompt=prompt_b,
        workspace=ws,
        sid="sid-b",
        event_type="pre_invocation",
        injected=False,
        skipped_reason="skipped_by_llm",
        prompt_hash=normalize_prompt_hash(prompt_b),
        data_dir=tmp_path,
    )
    req_pre_skip_event = {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": "[FrostByte Live Git State | fb_sid=sid-b] earlier turn"}],
            },
            {"role": "model", "parts": [{"text": "ok"}]},
            {
                "role": "user",
                "parts": [{"text": f"Active Workspaces:\n- {ws.as_posix()}\n<USER_REQUEST>\n{prompt_b}\n</USER_REQUEST>"}],
            },
        ],
    }
    res_b = opt.optimize(req_pre_skip_event, target=target, is_helper=False)
    assert res_b.headshot_injected is False
    assert calls == []

    # Case C: Direct headless BYOM client (no PreInvocation markers and no recent pre_invocation event)
    req_direct = {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": f"Active Workspaces:\n- {ws.as_posix()}\n<USER_REQUEST>\ncek auth logic\n</USER_REQUEST>"}],
            }
        ],
    }
    res_c = opt.optimize(req_direct, target=target, is_helper=False)
    assert res_c.headshot_injected is True
    assert calls == ["cek auth logic"]


def test_fast_service_tier_payload_and_response_extraction() -> None:
    prov = BYOMProviderConfig(id="openai", name="OpenAI", dialect="openai-responses", base_url="https://api.openai.com/v1")
    m_fast = BYOMModelConfig(id="gpt-5.3-codex", fast=True)
    m_normal = BYOMModelConfig(id="gpt-5.3-codex", fast=False)
    m_non_gpt = BYOMModelConfig(id="o3-mini", fast=True)
    req = {"contents": [{"role": "user", "parts": [{"text": "ping"}]}]}

    p_fast = gemini_to_openai_responses(req, provider=prov, model=m_fast, stream=False)
    p_normal = gemini_to_openai_responses(req, provider=prov, model=m_normal, stream=False)
    p_other = gemini_to_openai_responses(req, provider=prov, model=m_non_gpt, stream=False)
    assert p_fast.get("service_tier") == "priority"
    assert "service_tier" not in p_normal
    assert "service_tier" not in p_other

    m_rt = BYOMModelConfig.from_dict(m_fast.to_dict())
    assert m_rt.fast is True

    _, usage = openai_responses_to_gemini_unary(
        {
            "status": "completed",
            "service_tier": "priority",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
            "usage": {"input_tokens": 50, "output_tokens": 10},
        },
        model_version="openai/gpt-5.3-codex",
    )
    assert usage["service_tier"] == "priority"


def test_proxy_validation_no_proxy_and_socks5_tunnel() -> None:
    assert validate_proxy_url("socks5://127.0.0.1:1080") == "socks5://127.0.0.1:1080"
    assert validate_proxy_url("socks5h://user:pass@proxy.example.com:1080") == "socks5h://user:pass@proxy.example.com:1080"
    with pytest.raises(ValueError):
        validate_proxy_url("ftp://proxy.example.com:21")
    with pytest.raises(ValueError):
        validate_proxy_url("socks5://169.254.169.254:1080")

    assert should_bypass_proxy("http://127.0.0.1:11434/v1", no_proxy="") is True
    assert should_bypass_proxy("https://api.internal.corp/v1", no_proxy=".internal.corp,10.0.0.0/8") is True
    assert should_bypass_proxy("http://10.20.30.40:8080/v1", no_proxy="10.0.0.0/8") is True
    assert should_bypass_proxy("https://api.openai.com:443/v1", no_proxy="api.openai.com:8443") is False
    assert should_bypass_proxy("https://api.openai.com:443/v1", no_proxy="api.openai.com:443") is True
    assert should_bypass_proxy("https://api.openai.com/v1", no_proxy="*") is True

    class _TargetHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            body = b'{"ok":true,"via":"socks5h"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    target_srv = ThreadingHTTPServer(("127.0.0.1", 0), _TargetHandler)
    target_port = target_srv.server_address[1]
    threading.Thread(target=target_srv.serve_forever, daemon=True).start()

    socks_seen: dict[str, Any] = {}
    socks_listen = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    socks_listen.bind(("127.0.0.1", 0))
    socks_listen.listen(2)
    socks_port = socks_listen.getsockname()[1]

    def _run_mock_socks5() -> None:
        conn, _ = socks_listen.accept()
        try:
            ver, nmethods = conn.recv(2)
            methods = conn.recv(nmethods)
            socks_seen["methods"] = list(methods)
            conn.sendall(b"\x05\x02")
            aver, ulen = conn.recv(2)
            uname = conn.recv(ulen).decode("utf-8")
            plen = conn.recv(1)[0]
            passwd = conn.recv(plen).decode("utf-8")
            socks_seen["auth"] = (uname, passwd)
            conn.sendall(b"\x01\x00")
            hdr = conn.recv(4)
            atyp = hdr[3]
            if atyp == 0x03:
                alen = conn.recv(1)[0]
                dest_host = conn.recv(alen).decode("utf-8")
            else:
                dest_host = "127.0.0.1"
            dest_port = struct.unpack("!H", conn.recv(2))[0]
            socks_seen["dest"] = (atyp, dest_host, dest_port)
            upstream = socket.create_connection(("127.0.0.1", target_port), timeout=5.0)
            conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", target_port))

            def _pipe(src, dst):
                try:
                    while True:
                        d = src.recv(4096)
                        if not d:
                            break
                        dst.sendall(d)
                except OSError:
                    pass
                finally:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            t1 = threading.Thread(target=_pipe, args=(conn, upstream), daemon=True)
            t2 = threading.Thread(target=_pipe, args=(upstream, conn), daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)
            upstream.close()
        finally:
            conn.close()

    threading.Thread(target=_run_mock_socks5, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://mock.socks.test:{target_port}/ping", method="GET")
        with open_provider_request(
            req,
            timeout=5.0,
            proxy_url=f"socks5h://alice:s3cret@127.0.0.1:{socks_port}",
            no_proxy="",
        ) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data == {"ok": True, "via": "socks5h"}
        assert socks_seen["auth"] == ("alice", "s3cret")
        assert socks_seen["dest"] == (0x03, "mock.socks.test", target_port)
    finally:
        socks_listen.close()
        target_srv.shutdown()
        target_srv.server_close()


def test_presets_opencode_headers_pricing_and_model_metadata_enrichment() -> None:
    for expected in (
        "openai-responses", "gemini", "aimlapi", "undersky",
        "nvidia", "codestral", "cerebras", "workers-ai", "opencode-go",
    ):
        assert expected in PROVIDER_PRESETS

    prov = BYOMProviderConfig(
        id="opencode-go", name="OpenCode Go",
        dialect="openai-compatible", base_url="https://opencode.ai/zen/v1",
    )
    hdrs = apply_opencode_go_headers(prov, {"Content-Type": "application/json"}, session_id="sid-42")
    assert hdrs["x-opencode-session"] == "sid-42"
    assert hdrs["x-session-id"] == "sid-42"
    assert hdrs["x-opencode-client"] == "frostbyte-byom"

    m = BYOMModelConfig(
        id="claude-sonnet-4-20250514",
        input_per_m=2.0,
        output_per_m=10.0,
        cache_read_per_m=0.2,
        cache_create_per_m=2.5,
    )
    m2 = BYOMModelConfig.from_dict(m.to_dict())
    assert m2.input_per_m == 2.0 and m2.cache_read_per_m == 0.2
    costs = estimate_model_cost_usd(
        m2, prompt_tokens=1_000_000, output_tokens=100_000, cached_tokens=500_000, cache_create_tokens=100_000
    )
    assert costs["estimated_cost_usd"] == pytest.approx(2.15, abs=1e-5)
    assert costs["reference_cost_usd"] is not None and costs["reference_cost_usd"] > costs["estimated_cost_usd"]

    class _ModelsHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            payload = {
                "data": [
                    {
                        "id": "openrouter/model-x",
                        "name": "Model X",
                        "context_length": 200000,
                        "top_provider": {"max_completion_tokens": 32768},
                        "supported_parameters": ["tools", "reasoning", "temperature"],
                        "architecture": {"modality": "text+image->text"},
                        "pricing": {"prompt": "0.000003", "completion": "0.000015", "input_cache_read": "0.0000003"},
                    }
                ]
            }
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        res = fetch_provider_models(base_url=f"http://127.0.0.1:{port}/v1")
        assert res["ok"] is True
        assert res["models"] == ["openrouter/model-x"]
        meta = res["model_metadata"]["openrouter/model-x"]
        assert meta["context_window"] == 200000
        assert meta["max_output_tokens"] == 32768
        assert meta["supports_tools"] is True
        assert meta["reasoning"] is True
        assert meta["supports_images"] is True
        assert meta["pricing"]["input_per_m"] == pytest.approx(3.0)
        assert meta["pricing"]["output_per_m"] == pytest.approx(15.0)
        assert meta["pricing"]["cache_read_per_m"] == pytest.approx(0.3)
    finally:
        srv.shutdown()
        srv.server_close()


def test_mcp_byom_readonly_tools(tmp_path: Path) -> None:
    cfg_b = BYOMConfig(
        enabled=True,
        proxy_url="socks5://user:topsecret@proxy.local:1080",
        providers=[
            BYOMProviderConfig(
                id="openai", name="OpenAI", dialect="openai-responses",
                base_url="https://api.openai.com/v1", api_key="sk-live-secret-999",
                models=[BYOMModelConfig(id="gpt-5.3-codex", fast=True, input_per_m=1.75, output_per_m=14.0)],
            )
        ],
        routing=BYOMRoutingConfig(fallback_order=["openai/gpt-5.3-codex"]),
    )
    save_byom_config(cfg_b, tmp_path)
    (tmp_path / "usage.jsonl").write_text(
        json.dumps({
            "transport": "byom", "status_code": 200, "prompt_tokens": 1000, "cached_tokens": 800,
            "output_tokens": 200, "estimated_cost_usd": 0.004, "reference_cost_usd": 0.005,
            "service_tier": "priority", "fallback_chain": [{"target": "a"}, {"target": "b"}],
        }) + "\n",
        encoding="utf-8",
    )

    fb_cfg = Config(data_dir=tmp_path / "fb_data")
    for tool_name in ("byom_status", "byom_stats", "byom_routes", "byom_models"):
        resp = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": {"mitm_dir": str(tmp_path)}}},
            fb_cfg,
        )
        assert resp is not None and not resp["result"].get("isError")
        text = resp["result"]["content"][0]["text"]
        assert "sk-live-secret-999" not in text
        assert "topsecret" not in text
        doc = json.loads(text)
        if tool_name == "byom_status":
            assert doc["active_models"] == 1
        elif tool_name == "byom_stats":
            assert doc["records"] == 1
            assert doc["cache_hit_pct"] == 80.0
            assert doc["service_tiers"] == {"priority": 1}
            assert doc["fallback_requests"] == 1
        elif tool_name == "byom_routes":
            assert doc["routing"]["fallback_order"] == ["openai/gpt-5.3-codex"]
        elif tool_name == "byom_models":
            assert doc["count"] == 1 and doc["models"][0]["fast"] is True


def test_catalog_fetch_tracker_and_cli_parity(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    srv = create_byom_server(host="127.0.0.1", port=0, mitm_dir=tmp_path)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg_b = BYOMConfig(
            enabled=True,
            host="127.0.0.1",
            port=port,
            providers=[
                BYOMProviderConfig(
                    id="openai", name="OpenAI", dialect="openai-responses",
                    base_url="https://api.openai.com/v1", api_key="sk-secret-xyz",
                    models=[BYOMModelConfig(id="gpt-5.3-codex")],
                )
            ],
            routing=BYOMRoutingConfig(
                fallback_order=["openai/gpt-5.3-codex", "ghost/missing-model"],
                background_model="ghost/missing-bg",
            ),
        )
        save_byom_config(cfg_b, tmp_path)

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1beta/models",
            headers={"User-Agent": "antigravity-language-server/1.5"},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            assert resp.status == 200

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/catalog/fetches", timeout=5.0) as resp:
            cf = json.loads(resp.read().decode("utf-8"))
        assert cf["ok"] is True and cf["count"] == 1
        assert "antigravity-language-server" in cf["fetches"][0]["user_agent"]

        rc = cli_main(["byom", "verify", "--mitm-dir", str(tmp_path), "--json"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 1
        assert out["gateway_healthy"] is True
        assert out["catalog_fetch_count"] == 1
        assert out["orphan_fallbacks"] == ["ghost/missing-model"]

        rc = cli_main(["byom", "fix", "--no-sync", "--mitm-dir", str(tmp_path), "--json"])
        out_fix = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out_fix["removed_orphan_fallbacks"] == ["ghost/missing-model"]
        assert "background_model=ghost/missing-bg" in out_fix["cleaned_roles"]

        rc = cli_main(["byom", "verify", "--mitm-dir", str(tmp_path), "--json"])
        out_ok = json.loads(capsys.readouterr().out)
        assert rc == 0 and out_ok["ok"] is True

        rc = cli_main(["byom", "env", "--shell", "json", "--mitm-dir", str(tmp_path)])
        env_doc = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert env_doc["GOOGLE_API_KEY"] == BYOM_LOCAL_API_KEY
        assert "GEMINI_API_KEY" not in env_doc

        rc = cli_main([
            "byom", "settings", "--proxy-url", "socks5h://127.0.0.1:1080",
            "--pool-mode", "round_robin", "--mitm-dir", str(tmp_path), "--json",
        ])
        st_doc = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert st_doc["proxy_url"] == "socks5h://127.0.0.1:1080"
        assert st_doc["chatgpt_pool_mode"] == "round_robin"

        rc = cli_main([
            "byom", "add-provider", "--preset", "gemini", "--model", "gemini-2.5-pro",
            "--efforts", "low,medium,high", "--default-effort", "medium", "--hidden", "--fast",
            "--mitm-dir", str(tmp_path), "--json",
        ])
        assert rc == 0
        _ = capsys.readouterr()
        reloaded = load_byom_config(tmp_path)
        g_prov = next(p for p in reloaded.providers if p.id == "gemini")
        assert g_prov.models[0].thinking_efforts == ["low", "medium", "high"]
        assert g_prov.models[0].default_thinking_level == "medium"
        assert g_prov.models[0].hidden is True
        assert g_prov.models[0].fast is True

        rc = cli_main(["byom", "report", "--mitm-dir", str(tmp_path)])
        md = capsys.readouterr().out
        assert rc == 0
        assert "# FrostByte BYOM Diagnostic Report" in md
        assert "sk-secret-xyz" not in md
    finally:
        srv.shutdown()
        srv.server_close()


def test_ide_sync_vscode_extension_and_omit_gemini_key(tmp_path: Path) -> None:
    ide_p = tmp_path / "ide" / "User" / "settings.json"
    cli_p = tmp_path / "cli" / "settings.json"
    vsc_p = tmp_path / "vscode" / "User" / "settings.json"
    ide_p.parent.mkdir(parents=True)
    vsc_p.parent.mkdir(parents=True)
    ide_p.write_text('{\n  // ide comment\n  "editor.tabSize": 2\n}\n', encoding="utf-8")
    vsc_p.write_text('{\n  // vscode comment\n  "editor.fontSize": 13\n}\n', encoding="utf-8")

    cfg = BYOMConfig(
        enabled=True,
        host="127.0.0.1",
        port=8788,
        providers=[
            BYOMProviderConfig(
                id="openai", name="OpenAI", dialect="openai-responses",
                base_url="https://api.openai.com/v1",
                models=[BYOMModelConfig(id="gpt-5")],
            )
        ],
    )
    res = apply_sync(
        cfg,
        mitm_dir=tmp_path,
        ide_settings_path=ide_p,
        cli_settings_path=cli_p,
        vscode_settings_path=vsc_p,
        sync_vscode_extension=True,
        omit_gemini_api_key=True,
    )
    assert res["ok"] is True
    assert res["status"]["vscode"]["in_sync"] is True
    assert res["status"]["ide"]["in_sync"] is True

    raw_ide = ide_p.read_text(encoding="utf-8")
    assert "// ide comment" in raw_ide
    assert "GOOGLE_API_KEY" in raw_ide
    assert "GEMINI_API_KEY" not in raw_ide

    raw_vsc = vsc_p.read_text(encoding="utf-8")
    assert "// vscode comment" in raw_vsc
    assert "google.google-antigravity.apiBaseUrl" in raw_vsc

    rem = remove_sync(
        cfg,
        mitm_dir=tmp_path,
        ide_settings_path=ide_p,
        cli_settings_path=cli_p,
        vscode_settings_path=vsc_p,
    )
    assert rem["ok"] is True
    assert "google.google-antigravity.apiBaseUrl" not in vsc_p.read_text(encoding="utf-8")
    assert "// vscode comment" in vsc_p.read_text(encoding="utf-8")
    st_after = get_sync_status(cfg, mitm_dir=tmp_path, ide_settings_path=ide_p, cli_settings_path=cli_p, vscode_settings_path=vsc_p)
    assert st_after["vscode"]["in_sync"] is False


def test_dashboard_byom_p1_p2_endpoints_round_trip(tmp_path):
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer
    from frostbyte.config import Config
    from frostbyte.dashboard import make_handler

    cfg = BYOMConfig(
        enabled=True,
        providers=[
            BYOMProviderConfig(
                id="chatgpt",
                name="ChatGPT",
                dialect="openai-responses",
                base_url="https://chatgpt.com/backend-api/codex",
                models=[BYOMModelConfig(id="gpt-5.4", name="gpt-5.4", alias="gpt-5.4")],
            )
        ],
    )
    save_byom_config(cfg, tmp_path)
    (tmp_path / "usage.jsonl").write_text(
        json.dumps(
            {
                "transport": "byom",
                "status_code": 200,
                "estimated_cost_usd": 0.0125,
                "reference_cost_usd": 0.025,
                "service_tier": "priority",
                "fallback_chain": [{"provider": "p1"}, {"provider": "chatgpt"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    fb_cfg = Config(data_dir=tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(fb_cfg, mitm_dir=tmp_path, mitm_port=59999))
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        def _req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            r = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=data,
                method=method,
                headers={"Content-Type": "application/json"} if data is not None else {},
            )
            try:
                with opener.open(r, timeout=3) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        # 1. /api/byom/state exposes telemetry & catalog_fetches
        st_code, st_data = _req("GET", "/api/byom/state")
        assert st_code == 200 and st_data["ok"] is True
        assert st_data["telemetry"]["records"] == 1
        assert st_data["telemetry"]["fallback_requests"] == 1
        assert st_data["telemetry"]["service_tiers"] == {"priority": 1}
        assert st_data["telemetry"]["estimated_cost_usd"] == 0.0125
        assert "catalog_fetches" in st_data

        # 2. /api/byom/model/toggle round-trip for fast + pricing
        c1, d1 = _req(
            "POST",
            "/api/byom/model/toggle",
            {"provider_id": "chatgpt", "model_id": "gpt-5.4", "fast": True, "input_per_m": 2.5, "output_per_m": 15.0},
        )
        assert c1 == 200 and d1["ok"] is True
        m0 = d1["config"]["providers"][0]["models"][0]
        assert m0["fast"] is True
        assert m0["input_per_m"] == 2.5 and m0["output_per_m"] == 15.0

        # Revert fast back to False
        c2, d2 = _req("POST", "/api/byom/model/toggle", {"provider_id": "chatgpt", "model_id": "gpt-5.4", "fast": False})
        assert c2 == 200 and bool(d2["config"]["providers"][0]["models"][0].get("fast", False)) is False

        # Negative pricing rejected
        c_bad_p, d_bad_p = _req(
            "POST",
            "/api/byom/model/toggle",
            {"provider_id": "chatgpt", "model_id": "gpt-5.4", "input_per_m": -1.0},
        )
        assert c_bad_p == 400 and d_bad_p["ok"] is False

        # 2b. /api/byom/model/toggle round-trip for context_window & max_tokens
        c_cw, d_cw = _req(
            "POST",
            "/api/byom/model/toggle",
            {"provider_id": "chatgpt", "model_id": "gpt-5.4", "context_window": 512000, "max_tokens": 65536},
        )
        assert c_cw == 200 and d_cw["ok"] is True
        m0_cw = d_cw["config"]["providers"][0]["models"][0]
        assert m0_cw["context_window"] == 512000
        assert m0_cw["max_tokens"] == 65536

        # Invalid context_window / max_tokens rejected
        c_bad_cw, d_bad_cw = _req(
            "POST",
            "/api/byom/model/toggle",
            {"provider_id": "chatgpt", "model_id": "gpt-5.4", "context_window": 512},
        )
        assert c_bad_cw == 400 and d_bad_cw["ok"] is False
        c_bad_cw_bool, d_bad_cw_bool = _req(
            "POST",
            "/api/byom/model/toggle",
            {"provider_id": "chatgpt", "model_id": "gpt-5.4", "context_window": True},
        )
        assert c_bad_cw_bool == 400 and d_bad_cw_bool["ok"] is False

        # Re-saving provider without context_window preserves customized context_window
        c_psave, d_psave = _req(
            "POST",
            "/api/byom/provider",
            {
                "id": "chatgpt",
                "name": "ChatGPT",
                "dialect": "openai-responses",
                "base_url": "https://chatgpt.com/backend-api/codex",
                "auth_mode": "chatgpt-codex",
                "models": [{"id": "gpt-5.4", "name": "gpt-5.4", "alias": "gpt-5.4", "enabled": True, "reasoning": True}],
            },
        )
        assert c_psave == 200 and d_psave["ok"] is True
        assert d_psave["config"]["providers"][0]["models"][0]["context_window"] == 512000
        assert d_psave["config"]["providers"][0]["models"][0]["max_tokens"] == 65536

        # Dashboard HTML exposes inline BYOM context_window editor
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp_html:
            html_text = resp_html.read().decode("utf-8")
        assert "byom-ctx-input" in html_text
        assert "byomUpdateModelNumber" in html_text

        # 3. /api/byom/settings proxy_url socks5h round-trip + invalid scheme rejection
        c3, d3 = _req("POST", "/api/byom/settings", {"proxy_url": "socks5h://127.0.0.1:1080"})
        assert c3 == 200 and d3["config"]["proxy_url"] == "socks5h://127.0.0.1:1080"

        c_bad, d_bad = _req("POST", "/api/byom/settings", {"proxy_url": "ftp://127.0.0.1:21"})
        assert c_bad == 400 and d_bad["ok"] is False

        c4, d4 = _req("POST", "/api/byom/settings", {"proxy_url": ""})
        assert c4 == 200 and d4["config"].get("proxy_url", "") == ""
    finally:
        server.shutdown()
        server.server_close()
