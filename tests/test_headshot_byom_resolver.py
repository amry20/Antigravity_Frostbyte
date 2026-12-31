"""Deterministic regression tests for Head-Shot BYOM resolver compatibility across all dialects."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from frostbyte import headshot
from frostbyte.byom.config import BYOMConfig, BYOMModelConfig, BYOMProviderConfig, save_byom_config
from frostbyte.byom.gateway import _build_upstream_request
from frostbyte.byom.optimizer import BYOMRequestOptimizer
from frostbyte.byom.replay_cache import ReplayCache
from frostbyte.byom.router import ModelRouter
from frostbyte.byom.translators.openai_responses import gemini_to_openai_responses


def _make_multi_dialect_byom_config() -> BYOMConfig:
    return BYOMConfig(
        enabled=True,
        host="127.0.0.1",
        port=18788,
        providers=[
            BYOMProviderConfig(
                id="chatgpt",
                name="ChatGPT Auth",
                enabled=True,
                dialect="openai-responses",
                base_url="https://chatgpt.com/backend-api/codex",
                models=[
                    BYOMModelConfig(
                        id="gpt-6-sol",
                        enabled=True,
                        reasoning=True,
                        default_thinking_level="high",
                        thinking_efforts=["low", "medium", "high", "xhigh"],
                    )
                ],
            ),
            BYOMProviderConfig(
                id="openai",
                name="OpenAI",
                enabled=True,
                dialect="openai-responses",
                base_url="https://api.openai.com/v1",
                api_key="sk-test",
                models=[
                    BYOMModelConfig(
                        id="o4-mini",
                        enabled=True,
                        reasoning=True,
                        default_thinking_level="high",
                        thinking_efforts=["low", "medium", "high"],
                    )
                ],
            ),
            BYOMProviderConfig(
                id="openrouter",
                name="OpenRouter",
                enabled=True,
                dialect="openai-chat",
                base_url="https://openrouter.ai/api/v1",
                api_key="sk-test",
                models=[
                    BYOMModelConfig(
                        id="deepseek/deepseek-r1",
                        enabled=True,
                        reasoning=True,
                        default_thinking_level="high",
                    ),
                    BYOMModelConfig(
                        id="qwen/qwen-2.5:free",
                        enabled=True,
                        reasoning=False,
                        default_thinking_level="high",
                    ),
                ],
            ),
            BYOMProviderConfig(
                id="anthropic",
                name="Anthropic",
                enabled=True,
                dialect="anthropic-messages",
                base_url="https://api.anthropic.com",
                api_key="sk-ant-test",
                models=[
                    BYOMModelConfig(
                        id="claude-sonnet-4-5",
                        enabled=True,
                        reasoning=True,
                        default_thinking_level="high",
                    )
                ],
            ),
        ],
    )


@pytest.mark.parametrize(
    "provider,model,expected_wire",
    [
        ("chatgpt", "gpt-6-sol", {"reasoning_effort": "low", "no_temp": True, "no_max_cap": True}),
        ("openai", "o4-mini", {"reasoning_effort": "low", "no_temp": True, "no_low_cap": True}),
        ("openrouter", "deepseek/deepseek-r1", {"chat_reasoning_effort": "low", "no_temp": True, "no_low_cap": True}),
        ("openrouter", "qwen/qwen-2.5:free", {"chat_reasoning_effort": None, "temp_zero": True, "no_low_cap": True}),
        ("anthropic", "claude-sonnet-4-5", {"anthropic_thinking": {"type": "disabled"}, "no_temp": True, "no_low_cap": True}),
    ],
)
def test_byom_headshot_resolver_single_attempt_and_minimal_thinking_all_dialects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
    expected_wire: dict[str, Any],
) -> None:
    """Every BYOM dialect must succeed on attempt #1 (no 400 schema bounce), lower thinking effort,
    avoid reasoning-incompatible temperature, and avoid choking reasoning models with a 512-token cap."""
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_BYOM_THINKING", raising=False)
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir(parents=True, exist_ok=True)
    bcfg = _make_multi_dialect_byom_config()
    save_byom_config(bcfg, mitm_dir)

    opt_eng = BYOMRequestOptimizer(mitm_dir)
    rtr = ModelRouter(bcfg)
    rc = ReplayCache()

    captured_gateway_reqs: list[dict[str, Any]] = []
    captured_upstream_payloads: list[dict[str, Any]] = []

    def fake_open(opener: Any, req: Any, soft: float, **kwargs: Any) -> bytes:
        greq = json.loads(req.data.decode("utf-8"))
        captured_gateway_reqs.append(greq)

        # Run the REAL BYOM gateway router -> optimizer -> translator pipeline.
        # Any unsupported responseSchema/responseMimeType raises ValueError -> HTTP 400!
        ref = f"{provider}/{model}"
        targets = rtr.plan_targets(ref, greq)
        assert targets, f"ModelRouter failed to resolve {ref}"
        t = targets[0]
        ores = opt_eng.optimize(greq, target=t, is_helper=True)
        try:
            if t.provider.id == "chatgpt":
                pl = gemini_to_openai_responses(
                    ores.request,
                    provider=t.provider,
                    model=t.model,
                    stream=True,
                    effort=ores.effective_effort,
                    codex_backend=True,
                )
            else:
                _, _, raw_pl = _build_upstream_request(
                    t,
                    ores.request,
                    stream=False,
                    cfg=bcfg,
                    replay_cache=rc,
                    mitm_dir=mitm_dir,
                    effort_override=ores.effective_effort,
                )
                pl = json.loads(raw_pl)
        except ValueError as exc:
            import io
            import urllib.error

            raise urllib.error.HTTPError(
                req.full_url, 400, str(exc), hdrs=None, fp=io.BytesIO(str(exc).encode("utf-8"))
            ) from exc

        captured_upstream_payloads.append(pl)
        gem_resp = {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {"thought": True, "text": "brief check"},
                            {
                                "text": json.dumps(
                                    {
                                        "action": "read",
                                        "intent": "code_task",
                                        "context_required": False,
                                        "context_status": "not_needed",
                                        "targets": [{"path": "core.py", "mode": "symbol", "symbol": "calc"}],
                                        "reason": "ok",
                                    }
                                )
                            },
                        ],
                    }
                }
            ]
        }
        return json.dumps(gem_resp).encode("utf-8")

    monkeypatch.setattr(headshot.smart_router, "_open_url_with_hard_deadline", fake_open)

    err_box: dict[str, str] = {}
    resp, used_retry = headshot._call_headshot_llm(
        "Route this prompt.",
        provider=provider,
        model=model,
        mitm_dir=mitm_dir,
        timeout_sec=9.0,
        connect_timeout_sec=4.0,
        max_timeout_sec=30.0,
        tier2_caller=None,
        error_out=err_box,
        max_tokens=512,
    )

    assert resp is not None, f"Failed with error={err_box}"
    assert resp["action"] == "read"
    assert used_retry is False, "BYOM must not waste attempt #1 on a guaranteed-400 schema call"
    assert len(captured_gateway_reqs) == 1
    assert len(captured_upstream_payloads) == 1

    pl = captured_upstream_payloads[0]
    if "reasoning_effort" in expected_wire:
        assert (pl.get("reasoning") or {}).get("effort") == expected_wire["reasoning_effort"]
    if "chat_reasoning_effort" in expected_wire:
        assert pl.get("reasoning_effort") == expected_wire["chat_reasoning_effort"]
    if "anthropic_thinking" in expected_wire:
        assert pl.get("thinking") == expected_wire["anthropic_thinking"]
    if expected_wire.get("no_temp"):
        assert "temperature" not in pl
    if expected_wire.get("temp_zero"):
        assert pl.get("temperature") == 0.0
    if expected_wire.get("no_max_cap"):
        assert "max_output_tokens" not in pl
    if expected_wire.get("no_low_cap"):
        cap_val = pl.get("max_output_tokens") or pl.get("max_tokens")
        assert cap_val is None or cap_val >= 4096, f"Artificial low token cap {cap_val} chokes reasoning models"


def test_byom_headshot_timeout_does_not_retry_and_bad_json_retries_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timeout must never retry; bad_json retries at most once when wall budget remains."""
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir(parents=True, exist_ok=True)
    save_byom_config(_make_multi_dialect_byom_config(), mitm_dir)

    timeout_calls = 0

    def fake_timeout(*args: Any, **kwargs: Any) -> bytes:
        nonlocal timeout_calls
        timeout_calls += 1
        raise TimeoutError("deadline_exceeded")

    monkeypatch.setattr(headshot.smart_router, "_open_url_with_hard_deadline", fake_timeout)
    err_to: dict[str, str] = {}
    resp_to, retried_to = headshot._call_headshot_llm(
        "Route this.",
        provider="chatgpt",
        model="gpt-6-sol",
        mitm_dir=mitm_dir,
        timeout_sec=2.0,
        max_timeout_sec=2.0,
        tier2_caller=None,
        error_out=err_to,
    )
    assert resp_to is None
    assert retried_to is False
    assert timeout_calls == 1
    assert err_to.get("error") == "timeout"

    bad_calls = 0

    def fake_bad_then_ok(*args: Any, **kwargs: Any) -> bytes:
        nonlocal bad_calls
        bad_calls += 1
        txt = "not json at all" if bad_calls == 1 else '```json\n{"action":"skip","targets":[]}\n```'
        return json.dumps({"candidates": [{"content": {"parts": [{"text": txt}]}}]}).encode("utf-8")

    monkeypatch.setattr(headshot.smart_router, "_open_url_with_hard_deadline", fake_bad_then_ok)
    err_j: dict[str, str] = {}
    resp_j, retried_j = headshot._call_headshot_llm(
        "Route this.",
        provider="chatgpt",
        model="gpt-6-sol",
        mitm_dir=mitm_dir,
        timeout_sec=5.0,
        max_timeout_sec=5.0,
        tier2_caller=None,
        error_out=err_j,
    )
    assert resp_j == {"action": "skip", "targets": []}
    assert retried_j is True
    assert bad_calls == 2
