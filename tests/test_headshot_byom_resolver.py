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


def test_headshot_thinking_level_dashboard_api_ui_and_runtime_propagation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dashboard /api/headshot/config and UI persist thinking_level and propagate it to Native & BYOM."""
    import threading
    import urllib.error
    import urllib.request
    from frostbyte.config import Config
    from frostbyte.dashboard import ThreadingHTTPServer, make_handler

    ddir = tmp_path / "fb_data"
    mdir = ddir / "mitm"
    mdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    monkeypatch.setenv("FROSTBYTE_MITM_DIR", str(mdir))
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_THINKING", raising=False)
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_BYOM_THINKING", raising=False)
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_MODEL", raising=False)

    bcfg = _make_multi_dialect_byom_config()
    save_byom_config(bcfg, mdir)

    cfg = Config.from_env()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mdir, mitm_port=59999))
    port = srv.server_port
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base_url}/", timeout=3) as r_html:
            html = r_html.read().decode("utf-8")
        assert 'id="headshot-thinking-select"' in html
        for opt_val in ("auto", "none", "minimal", "low", "medium", "high"):
            assert f'value="{opt_val}"' in html

        with urllib.request.urlopen(f"{base_url}/api/headshot/config", timeout=3) as r_get:
            g0 = json.loads(r_get.read().decode("utf-8"))
        assert g0["ok"] is True
        assert g0["thinking_level"] == "auto"
        assert g0["thinking_source"] == "default"

        # Save thinking_level alone without altering model
        req_only_think = urllib.request.Request(
            f"{base_url}/api/headshot/config",
            data=json.dumps({"thinking_level": "medium"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_only_think, timeout=3) as r_p1:
            p1 = json.loads(r_p1.read().decode("utf-8"))
        assert p1["ok"] is True
        assert p1["thinking_level"] == "medium"
        assert p1["thinking_source"] == "config"
        assert p1["provider"] == "native"

        # Save both BYOM model + thinking_level
        req_both = urllib.request.Request(
            f"{base_url}/api/headshot/config",
            data=json.dumps({"ref": "chatgpt:gpt-6-sol", "thinking_level": "medium"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_both, timeout=3) as r_p2:
            p2 = json.loads(r_p2.read().decode("utf-8"))
        assert p2["ok"] is True
        assert p2["ref"] == "chatgpt:gpt-6-sol"
        assert p2["thinking_level"] == "medium"

        # Invalid thinking_level must be rejected with HTTP 400 and preserve saved state
        req_bad = urllib.request.Request(
            f"{base_url}/api/headshot/config",
            data=json.dumps({"thinking_level": "turbo_bogus"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_bad, timeout=3)
        assert exc_info.value.code == 400

        with urllib.request.urlopen(f"{base_url}/api/headshot/config", timeout=3) as r_reload:
            reloaded = json.loads(r_reload.read().decode("utf-8"))
        assert reloaded["ref"] == "chatgpt:gpt-6-sol"
        assert reloaded["thinking_level"] == "medium"
    finally:
        srv.shutdown()
        srv.server_close()

    # Verify runtime propagation to Native caller (reads config.json thinking_level='medium' -> 'MEDIUM')
    seen_native_thinking: list[str] = []

    def fake_native(prompt: str, **kw: Any) -> dict[str, Any]:
        seen_native_thinking.append(str(kw.get("thinking_level") or ""))
        return {"action": "skip", "targets": []}

    err_n: dict[str, str] = {}
    resp_n, _ = headshot._call_headshot_llm(
        "Hello",
        provider="native",
        model="gemini-3.5-flash-lite",
        mitm_dir=mdir,
        data_dir=ddir,
        timeout_sec=5.0,
        tier2_caller=fake_native,
        error_out=err_n,
    )
    assert resp_n == {"action": "skip", "targets": []}
    assert seen_native_thinking == ["MEDIUM"]

    # Verify runtime propagation to BYOM gateway payload (config.json 'medium' -> Codex effort='medium')
    captured_pl: list[dict[str, Any]] = []
    opt_eng = BYOMRequestOptimizer(mdir)
    rtr = ModelRouter(bcfg)

    def fake_byom_open(opener: Any, req: Any, soft: float, **kw: Any) -> bytes:
        greq = json.loads(req.data.decode("utf-8"))
        t = rtr.plan_targets("chatgpt/gpt-6-sol", greq)[0]
        ores = opt_eng.optimize(greq, target=t, is_helper=True)
        pl = gemini_to_openai_responses(
            ores.request, provider=t.provider, model=t.model, stream=True, effort=ores.effective_effort, codex_backend=True
        )
        captured_pl.append(pl)
        return json.dumps({"candidates": [{"content": {"parts": [{"text": '{"action":"skip","targets":[]}'}]}}]}).encode("utf-8")

    monkeypatch.setattr(headshot.smart_router, "_open_url_with_hard_deadline", fake_byom_open)
    err_b: dict[str, str] = {}
    resp_b, _ = headshot._call_headshot_llm(
        "Hello",
        provider="chatgpt",
        model="gpt-6-sol",
        mitm_dir=mdir,
        data_dir=ddir,
        timeout_sec=5.0,
        tier2_caller=None,
        error_out=err_b,
    )
    assert resp_b == {"action": "skip", "targets": []}
    assert (captured_pl[0].get("reasoning") or {}).get("effort") == "medium"

    # ENV override beats config.json
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_THINKING", "low")
    cfg_env = headshot.resolve_headshot_model_config(data_dir=ddir, mitm_dir=mdir)
    assert cfg_env["thinking_level"] == "low"
    assert cfg_env["thinking_source"] == "env"


@pytest.mark.parametrize("banner", [
    "Resolver model alternatif aktif.\n",
    "Model: BYOM — thinking high\n```json\n",
])
def test_resolver_banner_preserves_json_without_treating_banner_as_answer(banner: str) -> None:
    expected = {"action": "search", "context_required": False, "search_terms": ["timeout"]}
    text = banner + json.dumps(expected) + "\n```\nModel alternatif selesai."
    assert headshot._extract_outer_json_object(text) == expected
    assert headshot._extract_outer_json_object(banner + "Model sedang tidak tersedia.") is None


def test_banner_with_braces_before_json_still_extracts_valid_payload() -> None:
    """Edge case identified in real run15: non-JSON '{meta}' in banner must not abort scanning."""
    expected = {"action": "read", "targets": [], "context_required": False}
    text = "[Notice {provider=byom, mode=high}]\n" + json.dumps(expected)
    assert headshot._extract_outer_json_object(text) == expected


def test_byom_plain_text_router_target_modes_and_manifest_symbol_suffixes_verify(tmp_path: Path) -> None:
    """Regression from real run17 (gpt-6-luna high): non-schema BYOM models may emit mode='read'/'function' or manifest 'L1-L3' suffixes."""
    src = tmp_path / "resolver.py"
    src.write_text("def handle_timeout(x):\n    return x + 1\n\ndef parse_banner(s):\n    return s.strip()\n", encoding="utf-8")

    def router(prompt, **kwargs):
        assert '"mode":"symbol"' in prompt
        return {
            "action": "read",
            "intent": "code_task",
            "context_required": False,
            "context_status": "not_needed",
            "targets": [
                {"path": "resolver.py", "symbol": "handle_timeout L1-2", "mode": "function", "reason": "timeout logic"},
                {"path": "resolver.py", "symbol": "parse_banner()", "mode": "read", "reason": "banner logic"},
            ],
        }

    pack = headshot.build_headshot_pack(
        "Periksa timeout dan banner di resolver",
        tmp_path,
        known_files=["resolver.py"],
        auto_index_cbm=False,
        sid="byom-run17",
        tier2_caller=router,
        tier2_cache_dir=tmp_path / "cache",
        enable_preread=False,
    )
    assert len(pack.targets) == 2
    assert {t["qualname"] for t in pack.targets} == {"handle_timeout", "parse_banner"}


def _make_manifest(src_lines: list[str], *, ws_lines: list[str] | None = None, test_lines: list[str] | None = None) -> tuple[str, str]:
    import hashlib

    parts = ["SRC_MODULES:\n" + "\n".join(src_lines)]
    if ws_lines:
        parts.append("WORKSPACE_FILES:\n" + "\n".join(ws_lines))
    if test_lines:
        parts.append("TEST_FILES:\n" + "\n".join(test_lines))
    txt = "\n\n".join(parts)
    h = hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16]
    return txt, h


def _wrap_router_turn(manifest_body: str, prompt: str = "cek bug") -> str:
    return (
        "[STAGE: router]\n"
        f"USER_PROMPT:\n{json.dumps(prompt)}\n\n"
        f"REPO_MANIFEST:\n<UNTRUSTED_DATA>\n{manifest_body}\n</UNTRUSTED_DATA>\n\n"
        "ACTIVE_DIFF:\n<UNTRUSTED_DATA>\n\n</UNTRUSTED_DATA>\n"
    )


def test_differential_manifest_preserves_prefix_and_chains_edits_losslessly(tmp_path: Path) -> None:
    ddir = tmp_path / "data"
    sid = "diff-manifest-chain-01"
    base_src = [
        f"- src/pkg/mod_{i:02d}.py: fn_{i:02d} L1-20 [static_call_refs=1] contract=Detailed module {i:02d} contract documentation text for realistic manifest sizing."
        for i in range(25)
    ]
    base_tests = [f"- tests/test_mod_{i:02d}.py" for i in range(10)]
    m1, h1 = _make_manifest(base_src, test_lines=base_tests)

    # Turn 1: fresh session sends full manifest
    out1, mode1 = headshot.build_resolver_session_manifest_delta(
        sid, provider="chatgpt", model="gpt-6-luna", manifest_txt=m1, manifest_hash=h1, data_dir=ddir
    )
    assert mode1 == "full"
    assert out1 == m1
    headshot.append_resolver_session_turn(
        sid,
        user_text=_wrap_router_turn(out1, "turn 1"),
        model_text='{"action":"read","targets":[]}',
        stage="router",
        provider="chatgpt",
        model="gpt-6-luna",
        manifest_hash=h1,
        data_dir=ddir,
    )

    # Turn 2: identical manifest -> unchanged placeholder
    out2, mode2 = headshot.build_resolver_session_manifest_delta(
        sid, provider="chatgpt", model="gpt-6-luna", manifest_txt=m1, manifest_hash=h1, data_dir=ddir
    )
    assert mode2 == "unchanged"
    assert out2.startswith(f"[UNCHANGED_REPO_MANIFEST hash={h1}:")

    # Turn 3: 1 edited, 1 added, 1 removed -> lossless differential manifest
    src2 = list(base_src)
    src2[3] = "- src/pkg/mod_03.py: fn_03 L1-28 [static_call_refs=2] callers=main contract=Updated contract after bug fix."
    del src2[7]
    src2.append("- src/pkg/mod_new.py: helper_new L1-15 [static_call_refs=1] contract=Brand new helper module.")
    tests2 = list(base_tests) + ["- tests/test_mod_new.py"]
    m2, h2 = _make_manifest(src2, test_lines=tests2)
    out3, mode3 = headshot.build_resolver_session_manifest_delta(
        sid, provider="chatgpt", model="gpt-6-luna", manifest_txt=m2, manifest_hash=h2, data_dir=ddir
    )
    assert mode3 == "diff"
    assert out3.startswith(f"[DIFF_REPO_MANIFEST base_hash={h1} new_hash={h2}:")
    assert "src/pkg/mod_03.py: fn_03 L1-28" in out3
    assert "src/pkg/mod_new.py: helper_new L1-15" in out3
    assert "REMOVED:\n- src/pkg/mod_07.py" in out3
    assert "- tests/test_mod_new.py" in out3
    assert "src/pkg/mod_00.py" not in out3
    assert len(out3) < len(m2) * 0.25

    # Saving the diff turn MUST NOT mutate/supersede Turn 1's base manifest (prefix cache intact!)
    headshot.append_resolver_session_turn(
        sid,
        user_text=_wrap_router_turn(out3, "turn 3"),
        model_text='{"action":"read","targets":[]}',
        stage="router",
        provider="chatgpt",
        model="gpt-6-luna",
        manifest_hash=h2,
        data_dir=ddir,
    )
    hist_after_diff = headshot.load_resolver_session_history(sid, data_dir=ddir)
    turn1_text = hist_after_diff[0]["parts"][0]["text"]
    assert "[SUPERSEDED_REPO_MANIFEST" not in turn1_text
    assert m1 in turn1_text

    # Turn 4: chained diff #2 on top of diff #1 emits ONLY the newly edited file (not mod_03 again)
    src3 = list(src2)
    src3[10] = "- src/pkg/mod_11.py: fn_11 L1-40 [static_call_refs=3] contract=Second incremental edit."
    m3, h3 = _make_manifest(src3, test_lines=tests2)
    out4, mode4 = headshot.build_resolver_session_manifest_delta(
        sid, provider="chatgpt", model="gpt-6-luna", manifest_txt=m3, manifest_hash=h3, data_dir=ddir
    )
    assert mode4 == "diff"
    assert out4.startswith(f"[DIFF_REPO_MANIFEST base_hash={h2} new_hash={h3}:")
    assert "src/pkg/mod_11.py: fn_11 L1-40" in out4
    assert "src/pkg/mod_03.py" not in out4
    headshot.append_resolver_session_turn(
        sid,
        user_text=_wrap_router_turn(out4, "turn 4"),
        model_text='{"action":"read","targets":[]}',
        stage="router",
        provider="chatgpt",
        model="gpt-6-luna",
        manifest_hash=h3,
        data_dir=ddir,
    )

    # Turn 5: unchanged after diff #2 -> unchanged placeholder with h3
    out5, mode5 = headshot.build_resolver_session_manifest_delta(
        sid, provider="chatgpt", model="gpt-6-luna", manifest_txt=m3, manifest_hash=h3, data_dir=ddir
    )
    assert mode5 == "unchanged"
    assert out5.startswith(f"[UNCHANGED_REPO_MANIFEST hash={h3}:")

    # Switching model or compacting session MUST fall back to full manifest
    out_sw, mode_sw = headshot.build_resolver_session_manifest_delta(
        sid, provider="chatgpt", model="gpt-6.1-terra", manifest_txt=m3, manifest_hash=h3, data_dir=ddir
    )
    assert mode_sw == "full" and out_sw == m3

    c_res = headshot.compact_resolver_session(sid, reason="slash_compact_command", data_dir=ddir)
    assert c_res["compacted"] is True
    out_pc, mode_pc = headshot.build_resolver_session_manifest_delta(
        sid, provider="chatgpt", model="gpt-6-luna", manifest_txt=m3, manifest_hash=h3, data_dir=ddir
    )
    assert mode_pc == "full" and out_pc == m3


def test_differential_manifest_falls_back_to_full_on_large_rewrite_and_supersedes_old_diffs(tmp_path: Path) -> None:
    ddir = tmp_path / "data"
    sid = "diff-manifest-fallback-02"
    base_src = [
        f"- src/pkg/f_{i:02d}.py: fn_{i:02d} L1-20 [static_call_refs=1] contract=Base contract {i:02d} with extra detail to exceed stub threshold."
        for i in range(24)
    ]
    m1, h1 = _make_manifest(base_src)
    headshot.append_resolver_session_turn(
        sid,
        user_text=_wrap_router_turn(m1, "t1"),
        model_text='{"action":"read","targets":[]}',
        stage="router",
        provider="chatgpt",
        model="gpt-6-luna",
        manifest_hash=h1,
        data_dir=ddir,
    )
    # Small edit -> diff
    src_small = list(base_src)
    src_small[0] = "- src/pkg/f_00.py: fn_00 L1-25 [static_call_refs=2] contract=Small edit."
    m2, h2 = _make_manifest(src_small)
    diff2, mode2 = headshot.build_resolver_session_manifest_delta(
        sid, provider="chatgpt", model="gpt-6-luna", manifest_txt=m2, manifest_hash=h2, data_dir=ddir
    )
    assert mode2 == "diff"
    headshot.append_resolver_session_turn(
        sid,
        user_text=_wrap_router_turn(diff2, "t2"),
        model_text='{"action":"read","targets":[]}',
        stage="router",
        provider="chatgpt",
        model="gpt-6-luna",
        manifest_hash=h2,
        data_dir=ddir,
    )

    # Massive rewrite (>50% of files changed) -> must fall back to full manifest
    src_big = [
        f"- src/pkg/f_{i:02d}.py: fn_{i:02d} L1-99 [static_call_refs=9] contract=Rewritten contract {i:02d} everywhere across repo."
        for i in range(24)
    ]
    m3, h3 = _make_manifest(src_big)
    out3, mode3 = headshot.build_resolver_session_manifest_delta(
        sid, provider="chatgpt", model="gpt-6-luna", manifest_txt=m3, manifest_hash=h3, data_dir=ddir
    )
    assert mode3 == "full" and out3 == m3

    # Saving new full manifest supersedes BOTH old base manifest AND old diff block
    headshot.append_resolver_session_turn(
        sid,
        user_text=_wrap_router_turn(out3, "t3"),
        model_text='{"action":"read","targets":[]}',
        stage="router",
        provider="chatgpt",
        model="gpt-6-luna",
        manifest_hash=h3,
        data_dir=ddir,
    )
    hist = headshot.load_resolver_session_history(sid, data_dir=ddir)
    assert "[SUPERSEDED_REPO_MANIFEST" in hist[0]["parts"][0]["text"]
    assert "[SUPERSEDED_REPO_MANIFEST" in hist[2]["parts"][0]["text"]
    assert m3 in hist[4]["parts"][0]["text"]


def test_differential_manifest_fail_closed_when_base_manifest_missing_from_history(tmp_path: Path) -> None:
    ddir = tmp_path / "data"
    sid = "diff-manifest-missing-base-03"
    m1, h1 = _make_manifest(["- src/a.py: foo L1-10 [static_call_refs=1]"])
    # Store a turn that has last_manifest_hash=h1 but NO actual full REPO_MANIFEST in contents
    headshot.append_resolver_session_turn(
        sid,
        user_text="[STAGE: synthesis_hop_0]\nNo manifest here.",
        model_text='{"status":"ready"}',
        stage="synthesis_hop_0",
        provider="chatgpt",
        model="gpt-6-luna",
        manifest_hash=h1,
        data_dir=ddir,
    )
    # Even when hash matches, missing base manifest MUST fall back to full manifest (not UNCHANGED)
    out, mode = headshot.build_resolver_session_manifest_delta(
        sid, provider="chatgpt", model="gpt-6-luna", manifest_txt=m1, manifest_hash=h1, data_dir=ddir
    )
    assert mode == "full" and out == m1


