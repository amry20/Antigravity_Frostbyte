import json
import urllib.error

from frostbyte import debate_providers as dp

GOOD = ("ROOT CAUSE: x\nEVIDENCE: a.py:1\nDECISION: y\nRISKS: z\n"
        "VERIFY: pytest -q -> pass")


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Opener:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        item = self.payloads.pop(0)
        if isinstance(item, Exception):
            raise item
        return _Resp(item)


def _payload(text):
    return {"model": "m1", "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


def _env(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_SYNTH_API_KEY", "test-key-not-real")
    monkeypatch.setenv("FROSTBYTE_SYNTH_API_MODEL", "m1")
    monkeypatch.setenv("FROSTBYTE_SYNTH_API_BASE", "https://example.invalid/v1")


def test_api_chat_success_usage_and_no_key_leak(monkeypatch):
    _env(monkeypatch)
    op = _Opener([_payload(GOOD)])
    text, meta = dp.api_chat("prompt", opener=op)
    assert text == GOOD and meta["ok"] and meta["attempts"] == 1
    assert meta["usage"]["total_tokens"] == 15
    assert "test-key-not-real" not in json.dumps(meta)
    assert op.requests[0].headers.get("Authorization") == "Bearer test-key-not-real"


def test_api_chat_contract_retry_once(monkeypatch):
    _env(monkeypatch)
    op = _Opener([_payload("free form answer"), _payload(GOOD)])
    text, meta = dp.api_chat("prompt", opener=op)
    assert meta["ok"] and meta["attempts"] == 2 and text == GOOD


def test_api_chat_http_error_no_retry(monkeypatch):
    _env(monkeypatch)
    err = urllib.error.HTTPError("u", 401, "unauthorized", {}, None)
    text, meta = dp.api_chat("prompt", opener=_Opener([err]))
    assert text == "" and meta["error"] == "api_http_401"
    assert "test-key-not-real" not in json.dumps(meta)


def test_api_chat_unset_env(monkeypatch):
    monkeypatch.delenv("FROSTBYTE_SYNTH_API_KEY", raising=False)
    monkeypatch.delenv("FROSTBYTE_SYNTH_API_MODEL", raising=False)
    text, meta = dp.api_chat("prompt", opener=_Opener([]))
    assert text == "" and meta["error"] == "api_model_unset"


def test_validate_contract():
    assert dp.validate_synth_contract(GOOD)
    assert not dp.validate_synth_contract('{"tool": 1}')
    assert not dp.validate_synth_contract("ROOT CAUSE only")
    assert dp.validate_synth_contract("x" * 50, "challenge")
