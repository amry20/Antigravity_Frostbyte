"""Tests for the gemini-web2api sidecar transport adapter.

The sidecar owns the StreamGenerate/TLS/discovery layer; FrostByte keeps its
relay contract by mapping model names, calling the OpenAI-compatible endpoint,
and re-applying its own pacing + canned-retry + slot semantics.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from frostbyte import web_relay_client, web_relay_store


class _FakeProc:
    def __init__(self, api_key: str = "sk-test", port: int = 8081) -> None:
        self._fb_sidecar_api_key = api_key
        self._fb_sidecar_port = port
        self.returncode = None
        self.terminated = False

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = 0
        return 0

    def kill(self) -> None:
        self.terminated = True


def _body(text: str, model: str = "gemini-4-hydrogen") -> str:
    return json.dumps(
        {
            "id": "chatcmpl-x",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        }
    )


def test_map_model_and_think_suffix() -> None:
    assert web_relay_client._map_model_to_sidecar("fast", None, "gemini-4-hydrogen") == "gemini-4-hydrogen"
    assert web_relay_client._map_model_to_sidecar("pro", None, "x") == "gemini-4-neon"
    assert web_relay_client._map_model_to_sidecar("auto", None, "x") == "gemini-auto"
    assert web_relay_client._map_model_to_sidecar("", None, "gemini-default") == "gemini-default"
    assert web_relay_client._map_model_to_sidecar("gemini-3.6-flash", None, "x") == "gemini-3.6-flash"
    assert web_relay_client._sidecar_think_suffix("low") == "@think=0"
    assert web_relay_client._sidecar_think_suffix("high") == "@think=4"
    assert web_relay_client._sidecar_think_suffix("medium") == "@think=4"
    assert web_relay_client._sidecar_think_suffix("auto") == ""
    assert web_relay_client._sidecar_think_suffix(None, "thinking") == "@think=4"


def test_sidecar_turn_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    calls: list[dict[str, Any]] = []

    def _fake_post(url: str, api_key: str, payload: dict[str, Any], timeout: int, session_id: str = "") -> tuple[int, str]:
        calls.append({"url": url, "api_key": api_key, "payload": payload})
        return 200, _body("Sidecar answer")

    monkeypatch.setattr(web_relay_client, "_sidecar_post", _fake_post)
    res = web_relay_client._stream_gemini_turn_sidecar(
        prompt="hi", model="fast", mode_id=None, effort="high", relay_id="ws1",
        base_dir=tmp_path, account_id=None, timeout=60, deadline=time.monotonic() + 60,
        cancel_event=None, workspace_path=str(tmp_path),
    )
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["summary"]["display_text"] == "Sidecar answer"
    assert res["meta"]["transport"] == "sidecar"
    assert calls[0]["url"].endswith("/v1/chat/completions")
    assert calls[0]["api_key"] == "sk-gemini"
    assert calls[0]["payload"]["model"] == "gemini-4-hydrogen@think=4"
    assert calls[0]["payload"]["user"] == "ws1"
    assert calls[0]["payload"]["stream"] is False


def test_sidecar_turn_retries_canned_then_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "3")
    n = {"i": 0}

    def _fake_post(url: str, api_key: str, payload: dict[str, Any], timeout: int, session_id: str = "") -> tuple[int, str]:
        n["i"] += 1
        if n["i"] == 1:
            return 200, _body("I seem to be encountering an error. Can I try something else for you?")
        return 200, _body("Real answer")

    monkeypatch.setattr(web_relay_client, "_sidecar_post", _fake_post)
    res = web_relay_client._stream_gemini_turn_sidecar(
        prompt="hi", model="fast", mode_id=None, effort=None, relay_id="ws1",
        base_dir=tmp_path, account_id=None, timeout=60, deadline=time.monotonic() + 60,
        cancel_event=None, workspace_path=str(tmp_path),
    )
    assert res["ok"] is True
    assert res["summary"]["display_text"] == "Real answer"
    assert n["i"] == 2


def test_sidecar_turn_http_error_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "1")

    def _fake_post(url: str, api_key: str, payload: dict[str, Any], timeout: int, session_id: str = "") -> tuple[int, str]:
        return 502, json.dumps({"error": {"message": "upstream error"}})

    monkeypatch.setattr(web_relay_client, "_sidecar_post", _fake_post)
    res = web_relay_client._stream_gemini_turn_sidecar(
        prompt="hi", model="fast", mode_id=None, effort=None, relay_id="ws1",
        base_dir=tmp_path, account_id=None, timeout=60, deadline=time.monotonic() + 60,
        cancel_event=None, workspace_path=str(tmp_path),
    )
    assert res["ok"] is False
    assert res["status"] == "failed"
    assert res["http_status"] == "502"
    assert res["summary"]["errors"]


def test_stream_gemini_turn_routes_to_sidecar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROSTBYTE_RELAY_TRANSPORT", "sidecar")
    monkeypatch.setattr(web_relay_client, "_sidecar_reachable", lambda *a, **k: True)
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)

    def _fake_post(url: str, api_key: str, payload: dict[str, Any], timeout: int, session_id: str = "") -> tuple[int, str]:
        return 200, _body("routed via sidecar")

    monkeypatch.setattr(web_relay_client, "_sidecar_post", _fake_post)
    # The StreamGenerate http callback must NOT be used when sidecar is active.
    def _boom(*a: Any, **k: Any):
        raise AssertionError("StreamGenerate path used while sidecar transport active")

    monkeypatch.setattr(web_relay_client, "_stream_generate_http_callback", _boom)

    res = web_relay_client.stream_gemini_turn(prompt="hello", model="fast", relay_id="ws9", base_dir=tmp_path)
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["meta"]["transport"] == "sidecar"
    assert res["summary"]["display_text"] == "routed via sidecar"


def test_sidecar_enabled_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    from frostbyte import sidecar_manager as sm

    monkeypatch.delenv("FROSTBYTE_RELAY_TRANSPORT", raising=False)
    monkeypatch.delenv("FROSTBYTE_SIDECAR_AUTOSTART", raising=False)
    assert sm.enabled() is False
    monkeypatch.setenv("FROSTBYTE_RELAY_TRANSPORT", "sidecar")
    assert sm.enabled() is True


def test_sidecar_config_write_roundtrip(tmp_path: Path) -> None:
    from frostbyte import sidecar_manager as sm

    cfg = sm.build_config(port=8099, api_key="sk-abc", cookie_file="C:/x/cookie.txt", default_model="gemini-4-neon")
    path = sm.write_config(tmp_path / "gemini-web2api", cfg)
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["port"] == 8099
    assert loaded["api_keys"] == ["sk-abc"]
    assert loaded["cookie_file"] == "C:/x/cookie.txt"
    assert loaded["default_model"] == "gemini-4-neon"


def test_start_sidecar_supervisor_sets_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from frostbyte import sidecar_manager as sm

    fake = _FakeProc(api_key="sk-live", port=8081)
    monkeypatch.setattr(sm, "start_process", lambda **kw: fake)
    monkeypatch.setattr(sm, "health", lambda port, timeout=6.0: True)

    stop = threading.Event()
    th, state = sm.start_sidecar_supervisor(stop_event=stop, cookie_file="C:/x/cookie.txt", port=8081)
    for _ in range(40):
        if state.get("api_key"):
            break
        time.sleep(0.05)
    assert state["api_key"] == "sk-live"
    assert state["ready"] is True
    stop.set()
    th.join(timeout=6.0)
    assert fake.terminated is True


def test_start_process_missing_exe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from frostbyte import sidecar_manager as sm

    monkeypatch.setattr(sm, "default_sidecar_dir", lambda: tmp_path / "nowhere")
    with pytest.raises(FileNotFoundError):
        sm.start_process(cookie_file="")


def test_start_process_binds_on_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from frostbyte import sidecar_manager as sm

    (tmp_path / sm.EXE_NAME).write_bytes(b"MZfake")
    monkeypatch.setattr(sm.subprocess, "Popen", lambda *a, **k: _FakeProc())
    captured: dict[str, Any] = {}
    proc = sm.start_process(sidecar_dir=tmp_path, port=8081, cookie_file="", on_spawn=lambda p: captured.setdefault("bound", p))
    assert "bound" in captured  # every spawn is bound to the kill-on-close job
    assert proc is not None


def test_relay_transport_mode_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "x::y")
    monkeypatch.delenv("FROSTBYTE_RELAY_TRANSPORT", raising=False)
    assert web_relay_client._relay_transport_mode() == "auto"
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert web_relay_client._relay_transport_mode() == "sidecar"
    monkeypatch.setenv("FROSTBYTE_RELAY_TRANSPORT", "http")
    assert web_relay_client._relay_transport_mode() == "http"


def test_relay_ready_for_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    assert web_relay_client.relay_ready_for_dispatch({"logged_in": True}, tmp_path) is True
    monkeypatch.setattr(web_relay_client, "_relay_transport_mode", lambda: "sidecar")
    monkeypatch.setattr(web_relay_client, "_sidecar_reachable", lambda *a, **k: True)
    assert web_relay_client.relay_ready_for_dispatch({"logged_in": False}, tmp_path) is True
    monkeypatch.setattr(web_relay_client, "_sidecar_reachable", lambda *a, **k: False)
    assert web_relay_client.relay_ready_for_dispatch({"logged_in": False}, tmp_path) is False
    monkeypatch.setattr(web_relay_client, "_relay_transport_mode", lambda: "auto")
    assert web_relay_client.relay_ready_for_dispatch({"logged_in": False}, tmp_path) is False


def test_sidecar_falls_back_to_legacy_when_unreachable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROSTBYTE_RELAY_TRANSPORT", "sidecar")
    monkeypatch.setattr(web_relay_client, "_sidecar_reachable", lambda *a, **k: False)
    web_relay_store.save_cookie("__Secure-1PSID=a; SAPISID=b", base_dir=tmp_path)
    called = {"n": 0}

    def _spy(*a: Any, **k: Any):
        called["n"] += 1
        return 200, "{}"

    monkeypatch.setattr(web_relay_client, "_sidecar_post", _spy)
    monkeypatch.setattr(
        web_relay_client,
        "_stream_gemini_turn_unlocked",
        lambda **k: {"ok": False, "status": "failed", "meta": {"transport": "legacy"}, "summary": {}},
    )
    res = web_relay_client.stream_gemini_turn(prompt="hi", model="fast", relay_id="wsX", base_dir=tmp_path, timeout=20)
    assert called["n"] == 0  # sidecar not used when unreachable
    assert res["meta"]["transport"] == "legacy"


def test_sidecar_death_in_health_cache_falls_back_in_same_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symptom 2: if sidecar dies inside 15s health-cache window, invalidate cache and fall back to CDP/HTTP in same turn."""
    import time

    monkeypatch.setenv("FROSTBYTE_RELAY_TRANSPORT", "sidecar")
    web_relay_store.save_state({"logged_in": True, "sidecar_url": "http://127.0.0.1:8081"}, base_dir=tmp_path)
    web_relay_client._SIDECAR_HEALTH_CACHE["http://127.0.0.1:8081"] = (time.time(), True)

    post_calls = {"n": 0}
    fallback_calls = {"n": 0}

    def _dead_post(*_a: Any, **_k: Any) -> tuple[int, str]:
        post_calls["n"] += 1
        return 0, "URLError: [WinError 10061] Connection refused"

    def _fallback_turn(**_k: Any) -> dict[str, Any]:
        fallback_calls["n"] += 1
        return {
            "ok": True,
            "status": "completed",
            "meta": {"transport": "legacy"},
            "summary": {"text": "fallback ok", "display_text": "fallback ok"},
        }

    monkeypatch.setattr(web_relay_client, "_sidecar_post", _dead_post)
    monkeypatch.setattr(web_relay_client, "_stream_gemini_turn_unlocked", _fallback_turn)

    res = web_relay_client.stream_gemini_turn(prompt="hi", model="fast", relay_id="ws_fb", base_dir=tmp_path, timeout=20)
    assert post_calls["n"] == 1
    assert fallback_calls["n"] == 1
    assert res["ok"] is True
    assert res["meta"]["transport"] == "legacy"
    # Health cache must now be invalidated to False
    assert web_relay_client._SIDECAR_HEALTH_CACHE["http://127.0.0.1:8081"][1] is False


def test_debate_pins_sidecar_session_id_across_mid_debate_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symptom 3: X-Session-Id stays pinned to debate_sidecar_session_id even if generation bumps mid-debate."""
    from types import SimpleNamespace
    from frostbyte import collab_blackboard, debate_engine, debate_providers

    rdir = tmp_path / "wr"
    cdir = tmp_path / "collab"
    rdir.mkdir()
    cdir.mkdir()
    rid = "ws_debate_pin"
    sid = "sess_debate_pin"
    web_relay_store.save_relay(rid, {"conversation_id": "c_old", "generation": 2}, base_dir=rdir)
    board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
    providers = {"web_relay": SimpleNamespace(relay_id=rid, relay_dir=rdir)}

    board = debate_engine._sync_relay_chat(sid, board, providers, base_dir=cdir)
    pinned = board.get("debate_sidecar_session_id")
    assert pinned == f"{rid}:3"

    # Simulate mid-debate rotation bumping generation to 4
    web_relay_store.rotate_relay_session(rid, summary="mid-arc rotation", reason="turn_limit", base_dir=rdir)
    board["plan_debate_log"] = [{"role": "reviewer", "stance": "propose"}]
    board2 = debate_engine._sync_relay_chat(sid, board, providers, base_dir=cdir)
    assert board2.get("debate_sidecar_session_id") == pinned

    captured: list[str] = []

    def _fake_start_bg(**kw: Any) -> dict[str, Any]:
        captured.append(str(kw.get("session_id") or ""))
        return {"task_id": "task_12345678"}

    monkeypatch.setattr(web_relay_client, "start_background_turn", _fake_start_bg)
    from frostbyte import smart_router

    monkeypatch.setattr(
        smart_router,
        "_wait_until_terminal",
        lambda *_a, **_k: {
            "status": "completed",
            "display_text": '{"schema":"fb.debate.turn.v1","actor":"web_relay","stance":"accept","summary":"ok","confidence":0.9}',
        },
    )
    prov = debate_providers.WebRelayDebateProvider(relay_id=rid, relay_dir=rdir)
    prov.run_turn("hello", actor="web_relay", packet={"session_key": sid, "board": board2})
    assert captured == [pinned]


def test_sidecar_503_breaks_immediately_and_falls_back_same_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """502/503/504 from dead/unhealthy sidecar invalidates cache and falls back in 1 attempt (no retry sleep)."""
    import time

    monkeypatch.setenv("FROSTBYTE_RELAY_TRANSPORT", "sidecar")
    web_relay_store.save_state({"logged_in": True, "sidecar_url": "http://127.0.0.1:8081"}, base_dir=tmp_path)
    web_relay_client._SIDECAR_HEALTH_CACHE["http://127.0.0.1:8081"] = (time.time(), True)

    post_calls = {"n": 0}
    fallback_calls = {"n": 0}

    def _unhealthy_post(*_a: Any, **_k: Any) -> tuple[int, str]:
        post_calls["n"] += 1
        return 503, "Service Unavailable"

    def _fallback_turn(**_k: Any) -> dict[str, Any]:
        fallback_calls["n"] += 1
        return {
            "ok": True,
            "status": "completed",
            "meta": {"transport": "legacy"},
            "summary": {"text": "fallback ok", "display_text": "fallback ok"},
        }

    monkeypatch.setattr(web_relay_client, "_sidecar_post", _unhealthy_post)
    monkeypatch.setattr(web_relay_client, "_stream_gemini_turn_unlocked", _fallback_turn)

    res = web_relay_client.stream_gemini_turn(prompt="hi", timeout=30, base_dir=tmp_path)
    assert res["ok"] is True
    assert res["meta"]["transport"] == "legacy"
    assert post_calls["n"] == 1
    assert fallback_calls["n"] == 1
    assert web_relay_client._SIDECAR_HEALTH_CACHE["http://127.0.0.1:8081"][1] is False

