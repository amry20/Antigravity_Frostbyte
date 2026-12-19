"""Round 14: bridge escalation provider (mock HTTP, no live bridge)."""
import io
import json

from frostbyte import debate_providers as dp


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    def __init__(self, payload=None, exc=None):
        self.payload = payload
        self.exc = exc
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        if self.exc:
            raise self.exc
        return FakeResp(json.dumps(self.payload).encode())


def _payload(text):
    return {"model": "gemini-4-neon-medium",
            "choices": [{"message": {"content": text}}]}


def test_bridge_chat_success_strips_footer_and_hides_token(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_BRIDGE_TOKEN", "secret-token-value")
    opener = FakeOpener(_payload("ROOT CAUSE: x\n\n> [Context: ~6K est / 45 turns]"))
    text, meta = dp.bridge_chat("prompt", opener=opener)
    assert text == "ROOT CAUSE: x"
    assert meta["ok"] and meta["model"] == "gemini-4-neon-medium"
    assert "secret-token-value" not in json.dumps(meta)
    body = json.loads(opener.requests[0].data.decode())
    assert body["x_new_chat"] is True


def test_bridge_chat_http_failure_meta(monkeypatch):
    import urllib.error
    monkeypatch.setenv("FROSTBYTE_BRIDGE_TOKEN", "secret-token-value")
    opener = FakeOpener(exc=urllib.error.HTTPError("u", 409, "Conflict", {}, None))
    text, meta = dp.bridge_chat("prompt", opener=opener)
    assert text == "" and meta["error"] == "bridge_http_409"
    assert "secret-token-value" not in json.dumps(meta)


def test_bridge_provider_falls_back_to_native(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_BRIDGE_TOKEN", "secret-token-value")
    opener = FakeOpener(exc=ConnectionError("down"))
    called = {}

    def fake_native(self, prompt, *, actor="", packet=None):
        called["prompt"] = prompt
        return dp.DebateTurnResult(ok=True, provider="native_flash", turn={"actor": actor})

    monkeypatch.setattr(dp.NativeFlashDebateProvider, "run_turn", fake_native)
    res = dp.BridgeDebateProvider(opener=opener).run_turn("p", actor="challenger")
    assert res.ok and called["prompt"] == "p"
    assert res.session_meta["fallback"] is True
    assert res.session_meta["transport"] == "native_flash"
    assert "secret-token-value" not in json.dumps(res.session_meta)


def test_synth_backend_default_native(monkeypatch):
    monkeypatch.delenv("FROSTBYTE_SYNTH_BACKEND", raising=False)
    assert dp.synth_backend() == "native"
    monkeypatch.setenv("FROSTBYTE_SYNTH_BACKEND", "bridge")
    assert dp.synth_backend() == "bridge"


def test_session_per_task_blind_separate_shared_reused(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_BRIDGE_TOKEN", "secret-token-value")
    opener = FakeOpener(_payload("ok"))
    sess = dp.BridgeTaskSession("task-1", opener=opener)
    sess.chat("blind prompt", step="B-blind")
    sess.chat("plan prompt", step="plan")
    sess.chat("challenge prompt", step="challenge")
    sess.chat("synthesis prompt", step="synthesis")
    flags = [json.loads(r.data.decode())["x_new_chat"] for r in opener.requests]
    # blind fresh, first shared step fresh, later shared steps continue
    assert flags == [True, True, False, False]


def test_session_per_task_different_tasks_do_not_share(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_BRIDGE_TOKEN", "secret-token-value")
    opener = FakeOpener(_payload("ok"))
    a = dp.BridgeTaskSession("task-a", opener=opener)
    b = dp.BridgeTaskSession("task-b", opener=opener)
    a.chat("plan", step="plan")
    a.chat("synth", step="synthesis")
    b.chat("plan", step="plan")
    flags = [json.loads(r.data.decode())["x_new_chat"] for r in opener.requests]
    assert flags == [True, False, True]


def test_session_per_task_default_off(monkeypatch):
    monkeypatch.delenv("FROSTBYTE_BRIDGE_SESSION_PER_TASK", raising=False)
    assert dp.bridge_session_per_task() is False
    sess = dp.BridgeTaskSession("t", opener=FakeOpener(_payload("ok")))
    provider = dp.BridgeDebateProvider(session=sess)
    assert provider.session is None  # benchmark/fresh behaviour preserved
    monkeypatch.setenv("FROSTBYTE_BRIDGE_SESSION_PER_TASK", "1")
    assert dp.BridgeDebateProvider(session=sess).session is sess
