"""Credential-origin regressions for selective BYOM fixes; no network I/O."""
import io
import json
from unittest.mock import patch

import pytest

from frostbyte.byom.config import (
    MASKED_SECRET, BYOMConfig, BYOMProviderConfig, load_byom_config, save_byom_config,
)
from frostbyte.config import Config
from frostbyte.dashboard import make_handler


def post(tmp_path, endpoint, body):
    handler = object.__new__(make_handler(Config(data_dir=tmp_path), mitm_dir=tmp_path))
    raw = json.dumps(body).encode()
    handler.path = endpoint
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile = io.BytesIO(raw)
    results = []
    handler._send_json = lambda status, payload: results.append((int(status), payload))
    with patch("frostbyte.byom.gateway.fetch_provider_models", return_value={"ok": True, "models": []}) as fetch:
        handler.do_POST()
    return results[0], fetch


def saved_provider(tmp_path):
    provider = BYOMProviderConfig(
        id="p", name="Provider", dialect="openai-compatible",
        base_url="https://original.invalid/v1", api_key="dummy-original-secret",
        custom_headers={"X-Private": "dummy-header-secret"},
    )
    save_byom_config(BYOMConfig(providers=[provider]), tmp_path)
    return provider


@pytest.mark.parametrize("endpoint", ["/api/byom/fetch-models", "/api/byom/provider"])
def test_changed_origin_cannot_reuse_masked_credentials(tmp_path, endpoint):
    provider = saved_provider(tmp_path)
    body = provider.to_dict(mask_secrets=True)
    body.update(base_url="https://different.invalid/v1", provider_id="p")
    (status, _), fetch = post(tmp_path, endpoint, body)
    assert status == 400
    fetch.assert_not_called()
    assert load_byom_config(tmp_path).providers[0].base_url == provider.base_url


def test_fetch_same_origin_restores_saved_key(tmp_path):
    saved_provider(tmp_path)
    (status, _), fetch = post(tmp_path, "/api/byom/fetch-models", {
        "provider_id": "p", "base_url": "https://original.invalid/v2", "api_key": MASKED_SECRET,
    })
    assert status == 200
    assert fetch.call_args.kwargs["api_key"] == "dummy-original-secret"


def test_save_same_origin_restores_masked_key_and_header(tmp_path):
    provider = saved_provider(tmp_path)
    body = provider.to_dict(mask_secrets=True)
    body["base_url"] = "https://original.invalid/v2"
    (status, _), _ = post(tmp_path, "/api/byom/provider", body)
    assert status == 200
    saved = load_byom_config(tmp_path).providers[0]
    assert saved.api_key == provider.api_key
    assert saved.custom_headers == provider.custom_headers


def test_fetch_changed_origin_accepts_explicit_new_credentials(tmp_path):
    saved_provider(tmp_path)
    (status, _), fetch = post(tmp_path, "/api/byom/fetch-models", {
        "provider_id": "p", "base_url": "https://different.invalid/v1", "api_key": "dummy-new-secret",
    })
    assert status == 200
    assert fetch.call_args.kwargs["api_key"] == "dummy-new-secret"
