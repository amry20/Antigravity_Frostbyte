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
    assert web_relay_client._sidecar_think_suffix("low") == "@think=4"
    assert web_relay_client._sidecar_think_suffix("high") == "@think=0"
    assert web_relay_client._sidecar_think_suffix("medium") == "@think=2"
    assert web_relay_client._sidecar_think_suffix("auto") == ""
    assert web_relay_client._sidecar_think_suffix(None, "thinking") == "@think=0"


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
    assert calls[0]["payload"]["model"] == "gemini-4-hydrogen@think=0"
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


def test_dead_session_health_gating_no_failover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Dead/auth-unhealthy account is gated out before dispatch; never fails over to another account."""
    monkeypatch.setenv("FROSTBYTE_RELAY_TRANSPORT", "sidecar")
    monkeypatch.setattr(web_relay_client, "_sidecar_reachable", lambda *a, **k: True)
    web_relay_store.create_or_update_account("acct_dead", label="Dead", activate=True, base_dir=tmp_path)
    web_relay_store.save_cookie("__Secure-1PSID=dead", base_dir=tmp_path, account_id="acct_dead")
    web_relay_store.create_or_update_account("acct_live", label="Live", activate=False, base_dir=tmp_path)
    web_relay_store.save_cookie("__Secure-1PSID=live", base_dir=tmp_path, account_id="acct_live")
    web_relay_store.mark_account_auth_health("acct_dead", healthy=False, reason="sidecar_http_401_persisted", base_dir=tmp_path)

    st_dead = web_relay_store.load_state(base_dir=tmp_path, account_id="acct_dead")
    assert web_relay_client.relay_ready_for_dispatch(st_dead, tmp_path) is False
    accts = {a["account_id"]: a for a in web_relay_store.list_accounts(base_dir=tmp_path)}
    assert accts["acct_dead"]["auth_healthy"] is False
    assert "401" in accts["acct_dead"]["auth_invalid_reason"]
    assert accts["acct_live"]["auth_healthy"] is True

    post_calls = {"n": 0}

    def _spy_post(*_a: Any, **_k: Any) -> tuple[int, str]:
        post_calls["n"] += 1
        return 200, _body("should not run")

    monkeypatch.setattr(web_relay_client, "_sidecar_post", _spy_post)
    res = web_relay_client.stream_gemini_turn(prompt="hi", relay_id="ws_gate", base_dir=tmp_path, timeout=20)
    assert res["ok"] is False
    assert res["status"] == "failed"
    assert res["account_id"] == "acct_dead"
    assert res["stderr"] == "account_auth_unhealthy:acct_dead"
    assert res["meta"]["auth_gated"] is True
    assert post_calls["n"] == 0

    # Re-saving a fresh cookie clears auth_healthy=False for that account.
    web_relay_store.save_cookie("__Secure-1PSID=fresh", base_dir=tmp_path, account_id="acct_dead")
    assert web_relay_store.is_account_auth_healthy(base_dir=tmp_path, account_id="acct_dead") is True
    st_refreshed = web_relay_store.load_state(base_dir=tmp_path, account_id="acct_dead")
    assert web_relay_client.relay_ready_for_dispatch(st_refreshed, tmp_path) is True


def test_sidecar_401_recovery_syncs_and_reloads_once_single_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On 401, re-harvest active account via sync_session + bounded reload_sidecar, then retry once."""
    from frostbyte import sidecar_manager as sm

    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "2")
    web_relay_store.create_or_update_account("acct_a", label="A", activate=True, base_dir=tmp_path)
    web_relay_store.save_cookie("__Secure-1PSID=old", base_dir=tmp_path, account_id="acct_a")
    web_relay_store.create_or_update_account("acct_b", label="B", activate=False, base_dir=tmp_path)
    web_relay_store.save_cookie("__Secure-1PSID=b", base_dir=tmp_path, account_id="acct_b")

    events: list[str] = []

    def _fake_sync(*, account_id: str | None = None, base_dir: Any = None, **_k: Any) -> dict[str, Any]:
        events.append(f"sync:{account_id}")
        assert account_id == "acct_a"
        return {"logged_in": True, "auth_healthy": True}

    def _fake_reload(*, port: int | None = None, timeout: float = 12.0, **_k: Any) -> dict[str, Any]:
        events.append(f"reload:{port}")
        return {"reloaded": True, "healthy": True, "reason": "ok"}

    post_n = {"i": 0}

    def _fake_post(*_a: Any, **_k: Any) -> tuple[int, str]:
        post_n["i"] += 1
        events.append(f"post:{post_n['i']}")
        if post_n["i"] == 1:
            return 401, "unauthorized"
        return 200, _body("recovered reply")

    monkeypatch.setattr(web_relay_client, "sync_session", _fake_sync)
    monkeypatch.setattr(sm, "reload_sidecar", _fake_reload)
    monkeypatch.setattr(web_relay_client, "_sidecar_post", _fake_post)

    res = web_relay_client._stream_gemini_turn_sidecar(
        prompt="hi", model="fast", mode_id=None, effort=None, relay_id="ws_401_ok",
        base_dir=tmp_path, account_id=None, timeout=60, deadline=time.monotonic() + 60,
        cancel_event=None, workspace_path=str(tmp_path),
    )
    assert res["ok"] is True
    assert res["account_id"] == "acct_a"
    assert res["summary"]["display_text"] == "recovered reply"
    assert events == ["post:1", "sync:acct_a", "reload:8081", "post:2"]


def test_sidecar_401_persisted_marks_unhealthy_and_stops_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If 401 persists after 1 recovery+reload, mark account unhealthy and stop (no infinite retry)."""
    from frostbyte import sidecar_manager as sm

    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "5")
    web_relay_store.save_cookie("__Secure-1PSID=stale", base_dir=tmp_path)
    sync_calls = {"n": 0}
    reload_calls = {"n": 0}
    post_calls = {"n": 0}

    monkeypatch.setattr(web_relay_client, "sync_session", lambda **_k: (sync_calls.__setitem__("n", sync_calls["n"] + 1) or {"logged_in": True}))
    monkeypatch.setattr(sm, "reload_sidecar", lambda **_k: (reload_calls.__setitem__("n", reload_calls["n"] + 1) or {"reloaded": True, "healthy": True}))

    def _always_401(*_a: Any, **_k: Any) -> tuple[int, str]:
        post_calls["n"] += 1
        return 401, "unauthorized"

    monkeypatch.setattr(web_relay_client, "_sidecar_post", _always_401)
    res = web_relay_client._stream_gemini_turn_sidecar(
        prompt="hi", model="fast", mode_id=None, effort=None, relay_id="ws_401_fail",
        base_dir=tmp_path, account_id=None, timeout=60, deadline=time.monotonic() + 60,
        cancel_event=None, workspace_path=str(tmp_path),
    )
    assert res["ok"] is False
    assert res["status"] == "failed"
    assert res["stderr"] == "sidecar_http_401"
    assert sync_calls["n"] == 1
    assert reload_calls["n"] == 1
    assert post_calls["n"] == 2
    assert web_relay_store.is_account_auth_healthy(base_dir=tmp_path) is False


def test_sidecar_empty_200_reply_surfaces_explicit_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 200 with empty content must never report success or empty error."""
    monkeypatch.setenv("FROSTBYTE_WEB_MAX_RETRIES", "1")
    web_relay_store.save_cookie("__Secure-1PSID=ok", base_dir=tmp_path)
    monkeypatch.setattr(web_relay_client, "_sidecar_post", lambda *_a, **_k: (200, _body("   ")))
    res = web_relay_client._stream_gemini_turn_sidecar(
        prompt="hi", model="fast", mode_id=None, effort=None, relay_id="ws_empty",
        base_dir=tmp_path, account_id=None, timeout=60, deadline=time.monotonic() + 60,
        cancel_event=None, workspace_path=str(tmp_path),
    )
    assert res["ok"] is False
    assert res["status"] == "failed"
    assert res["stderr"] == "sidecar_empty_reply"
    assert res["summary"]["errors"] == [{"message": "sidecar_empty_reply"}]


def test_reload_sidecar_bounds_and_supervisor_fast_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    """reload_sidecar enforces no_active_supervisor, cooldown, window cap, and health timeout."""
    import threading
    from frostbyte import sidecar_manager as sm

    with sm._ACTIVE_SUPERVISORS_LOCK:
        sm._ACTIVE_SUPERVISORS.clear()

    assert sm.reload_sidecar(port=18081)["reason"] == "no_active_supervisor"

    stop_ev = threading.Event()
    fake_proc = _FakeProc(port=18081)
    st: dict[str, Any] = {"proc": fake_proc, "port": 18081, "ready": True, "reload_requested": False}
    with sm._ACTIVE_SUPERVISORS_LOCK:
        sm._ACTIVE_SUPERVISORS[18081] = {"state": st, "stop_event": stop_ev, "reload_timestamps": []}

    monkeypatch.setattr(sm, "health", lambda *_a, **_k: False)
    r1 = sm.reload_sidecar(port=18081, timeout=0.05, cooldown_sec=60.0, max_reloads_per_window=2)
    assert r1["reloaded"] is True
    assert r1["healthy"] is False
    assert r1["reason"] == "reload_health_timeout"
    assert fake_proc.terminated is True
    assert st["reload_requested"] is True

    r_cd = sm.reload_sidecar(port=18081, timeout=0.05, cooldown_sec=60.0, max_reloads_per_window=2)
    assert r_cd == {"reloaded": False, "healthy": False, "reason": "reload_cooldown"}

    def _healthy_after_restart(*_a: Any, **_k: Any) -> bool:
        st["ready"] = True
        return True

    monkeypatch.setattr(sm, "health", _healthy_after_restart)
    # Simulate supervisor setting ready=True as soon as health() is polled.
    import threading as _th
    _th.Timer(0.02, lambda: st.__setitem__("ready", True)).start()
    r2 = sm.reload_sidecar(port=18081, timeout=0.3, cooldown_sec=0.0, max_reloads_per_window=2)
    assert r2 == {"reloaded": True, "healthy": True, "reason": "ok"}

    r_cap = sm.reload_sidecar(port=18081, timeout=0.05, cooldown_sec=0.0, max_reloads_per_window=2)
    assert r_cap == {"reloaded": False, "healthy": False, "reason": "reload_window_cap"}

    with sm._ACTIVE_SUPERVISORS_LOCK:
        sm._ACTIVE_SUPERVISORS.clear()

