"""Offline regressions for provider-neutral optimization and cache lifecycle."""
import copy
import json
from unittest.mock import patch

import pytest

from frostbyte.byom.config import BYOMModelConfig, BYOMProviderConfig
from frostbyte.byom.optimizer import BYOMRequestOptimizer
from frostbyte.byom.replay_cache import ReplayCache
from frostbyte.byom.router import ResolvedTarget
from frostbyte.byom.sessions import SessionLifecycle, conversation_key
from frostbyte.byom.translators.anthropic import gemini_to_anthropic_messages
from frostbyte.byom.translators.openai_chat import gemini_to_openai_chat
from frostbyte.byom.translators.openai_responses import gemini_to_openai_responses
from frostbyte.mitm_summarizer import MODEL_CONDENSE_MARKER

DIALECTS = {
    "openai-compatible": gemini_to_openai_chat,
    "openai-responses": gemini_to_openai_responses,
    "anthropic-messages": gemini_to_anthropic_messages,
}


def target(dialect="openai-compatible", *, codex=False, maximum=16384):
    model = BYOMModelConfig(id="m", reasoning=True, default_thinking_level="high", max_tokens=maximum)
    provider = BYOMProviderConfig(
        id="p", name="P", dialect=dialect,
        base_url="https://chatgpt.com/backend-api/codex" if codex else "https://provider.invalid",
        auth_mode="chatgpt-codex" if codex else "api-key", models=[model],
    )
    return ResolvedTarget(provider=provider, model=model, effort="high", reason="explicit")


def request(identity="one"):
    return {
        "systemInstruction": {"parts": [{"text": f"Conversation ID: {identity}\nYou are helpful."}]},
        "contents": [{"role": "user", "parts": [{"text": "Explain this"}]}],
    }


def configure(path, **overrides):
    cfg = dict(externalize_large_responses=False, relocate_dynamic_sys_tags=False,
               minify_tool_schemas=False, compact_manifests=False)
    cfg.update(overrides)
    (path / "shaping_config.json").write_text(json.dumps(cfg), encoding="utf-8")


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("maximum", [32, 2048, 32000])
def test_translators_preserve_output_caps(dialect, maximum):
    t = target(dialect, maximum=8192)
    req = request()
    req["generation_config"] = {"max_output_tokens": maximum}
    out = DIALECTS[dialect](req, provider=t.provider, model=t.model, stream=False)
    field = "max_output_tokens" if dialect == "openai-responses" else "max_tokens"
    assert out[field] == min(maximum, 8192)
    if "thinking" in out:
        assert 1024 <= out["thinking"]["budget_tokens"] < out[field]


@pytest.mark.parametrize("budget", [0, 512, 1024, 1500])
def test_anthropic_numeric_thinking_cap_never_rounded_up(budget):
    t = target("anthropic-messages")
    req = request()
    req["generationConfig"] = {"thinkingConfig": {"thinkingBudget": budget}}
    out = gemini_to_anthropic_messages(req, provider=t.provider, model=t.model, stream=False)
    assert out.get("thinking", {}).get("budget_tokens", 0) <= budget
    assert ("thinking" in out) == (budget >= 1024)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_aliases_shaping_and_effort_reach_each_provider(tmp_path, dialect):
    configure(tmp_path, max_output_tokens_cap=256, adaptive_thinking=True)
    t = target(dialect)
    req = request()
    req["generation_config"] = {"max_output_tokens": 4096, "thinking_config": {"thinking_level": "HIGH"}}
    req["contents"] += [
        {"role": "model", "parts": [{"functionCall": {"name": "run", "args": {}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "run", "response": {"output": "ok"}}}]},
    ]
    before = copy.deepcopy(req)
    opt = BYOMRequestOptimizer(tmp_path).optimize(req, target=t)
    assert req == before
    assert opt.effective_effort == "low"
    assert not opt.stage_errors
    out = DIALECTS[dialect](opt.request, provider=t.provider, model=t.model, stream=False,
                            effort=opt.effective_effort)
    field = "max_output_tokens" if dialect == "openai-responses" else "max_tokens"
    assert out[field] == 256
    if dialect != "anthropic-messages":
        assert out.get("reasoning_effort", out.get("reasoning", {}).get("effort")) == "low"


def test_codex_limitations_are_explicit(tmp_path):
    configure(tmp_path, max_output_tokens_cap=1024, thinking_budget_cap=16384)
    req = request()
    req["generationConfig"] = {"maxOutputTokens": 4096}
    t = target("openai-responses", codex=True)
    opt = BYOMRequestOptimizer(tmp_path).optimize(req, target=t)
    assert "codex_backend_output_cap_unsupported" in opt.limitations
    assert "numeric_thinking_budget_not_supported_by_effort_api" in opt.limitations
    out = gemini_to_openai_responses(opt.request, provider=t.provider, model=t.model, stream=False, codex_backend=True)
    assert "max_output_tokens" not in out


def test_session_identity_stable_and_isolated():
    req = request()
    key = conversation_key(req)
    req["contents"].append({"role": "user", "parts": [{"text": "Next"}]})
    assert conversation_key(req) == key
    assert conversation_key(request("two")) != key
    anon = {"contents": [{"role": "user", "parts": [{"text": "Initial"}]}]}
    key = conversation_key(anon)
    anon["contents"].append({"role": "user", "parts": [{"text": "More"}]})
    assert conversation_key(anon) == key
    assert key.startswith("msg0:")


def test_prompt_cache_key_uses_conversation_not_dynamic_system():
    t = target("openai-responses")
    def translate(req):
        return gemini_to_openai_responses(req, provider=t.provider, model=t.model, stream=False)["prompt_cache_key"]
    req = request()
    key = translate(req)
    req["systemInstruction"]["parts"].append({"text": "Current time changed"})
    assert translate(req) == key
    assert translate(request("two")) != key


def test_replay_namespaces_share_global_budget_and_ttl():
    cache = ReplayCache(max_entries=2, max_bytes=2048, ttl_seconds=10)
    a, b = cache.scoped("provider:session-a"), cache.scoped("provider:session-b")
    a.store_openai_reasoning("id", "run", {}, "private a")
    assert b.lookup_openai_reasoning("id", "run", {}) is None
    assert cache.scoped("provider:session-a").lookup_openai_reasoning("id", "run", {}) == "private a"
    b.put("x", b"b")
    b.put("y", b"c")
    assert a.lookup_openai_reasoning("id", "run", {}) is None
    assert cache.stats()["entries"] == 2
    assert cache.stats()["bytes"] <= 2048
    b.clear()
    assert cache.stats() == {"entries": 0, "bytes": 0}
    with patch("frostbyte.byom.replay_cache.time.monotonic", return_value=100):
        a.put("ttl", b"data")
    with patch("frostbyte.byom.replay_cache.time.monotonic", return_value=111):
        assert a.get("ttl") is None


def test_lifecycle_restart_and_bounded_persistence(tmp_path):
    path = tmp_path / "sessions.json"
    state = SessionLifecycle(path)
    state.touch("one", 100)
    state.save()
    state = SessionLifecycle(path)
    _, idle, restarted = state.touch("one", 500)
    assert idle == 400 and restarted
    assert not state.touch("one", 501)[2]
    for i in range(200):
        state.touch(f"s{i}", 600 + i)
    state.save()
    assert len(SessionLifecycle(path).entries) == 128


def test_condense_model_history_without_network_or_subagent(tmp_path):
    configure(tmp_path, model_condense_enabled=True, model_condense_min_chars=2000, model_condense_budget=700)
    req = request()
    req["contents"] += [
        {"role": "model", "parts": [{"text": "\n".join(
            f"Check {i}: file src/frostbyte/dashboard.py line {i * 10} handled metric #{i}." for i in range(90)
        )}]},
        {"role": "user", "parts": [{"text": "Next?"}]},
    ]
    opt = BYOMRequestOptimizer(tmp_path).optimize(req, target=target())
    assert MODEL_CONDENSE_MARKER in json.dumps(opt.request)
    assert opt.wire_bytes < opt.raw_bytes
    assert not opt.stage_errors


def test_priority_boundary_and_restart_reach_rewriter(tmp_path):
    configure(tmp_path, auto_compact=True, compactor_priority="frostbyte_first", restart_compact=True,
              restart_compact_min_idle_sec=240, idle_compact_ttl_sec=300)
    req = request()
    t = target()
    optimizer = BYOMRequestOptimizer(tmp_path)
    with patch("frostbyte.byom.optimizer.time.time", return_value=100):
        optimizer.optimize(req, target=t)
    optimizer = BYOMRequestOptimizer(tmp_path)
    with patch.object(optimizer.rewriter, "apply", return_value={"skipped": True}) as rw, \
         patch("frostbyte.byom.optimizer.time.time", return_value=500):
        optimizer.optimize(req, target=t)
    assert rw.call_args.kwargs["auto_compact"]
    assert rw.call_args.kwargs["restart_compact"]
    assert rw.call_args.kwargs["idle_seconds"] == 400
    req["contents"].append({"role": "user", "parts": [{"functionResponse": {"name": "run", "response": {}}}]})
    with patch.object(optimizer.rewriter, "apply", return_value={"skipped": True}) as rw:
        optimizer.optimize(req, target=t)
    assert not rw.call_args.kwargs["auto_compact"]


def test_stage_failures_are_observable_not_silent(tmp_path):
    configure(tmp_path)
    optimizer = BYOMRequestOptimizer(tmp_path)
    with patch.object(optimizer.rewriter, "apply", side_effect=RuntimeError("sensitive details")):
        opt = optimizer.optimize(request(), target=target())
    assert "prefix_rewrite:RuntimeError" in opt.stage_errors
    assert "sensitive details" not in json.dumps(opt.stage_errors)


def test_expiry_prune_replays_frozen_cutoff(tmp_path, monkeypatch):
    configure(tmp_path)
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", "10")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_KEEP_TAIL_MSGS", "2")
    req = request()
    req["contents"] *= 8
    optimizer = BYOMRequestOptimizer(tmp_path)
    t = target()
    with patch("frostbyte.byom.optimizer.time.time", return_value=100):
        optimizer.optimize(req, target=t)
    prune_result = {"saved_chars": 100, "preserved_last_test_idx": None}
    with patch("frostbyte.byom.optimizer.prune_expired_tool_outputs", return_value=prune_result) as prune, \
         patch("frostbyte.byom.optimizer.time.time", return_value=120):
        assert optimizer.optimize(req, target=t).expired_saved_chars == 100
    assert prune.call_args.kwargs["keep_tail_msgs"] == 2
    req["contents"] += [{"role": "model", "parts": [{"text": "ok"}]}, {"role": "user", "parts": [{"text": "Next"}]}]
    with patch("frostbyte.byom.optimizer.prune_expired_tool_outputs", return_value=prune_result) as prune, \
         patch("frostbyte.byom.optimizer.time.time", return_value=121):
        optimizer.optimize(req, target=t)
    assert prune.call_args.kwargs["keep_tail_msgs"] == 4
    assert "pinned_preserved_test_idx" in prune.call_args.kwargs


def test_system_pin_never_restores_changed_uncatalogued_rules(tmp_path):
    configure(tmp_path)
    optimizer = BYOMRequestOptimizer(tmp_path)
    req = request()
    first = optimizer.optimize(req, target=target())
    req["systemInstruction"]["parts"].append({"text": "Never edit outside this workspace."})
    changed = optimizer.optimize(req, target=target())
    assert first.system_pin_action == "pinned"
    assert changed.system_pin_action == "refreshed"
    assert "Never edit outside this workspace." in json.dumps(changed.request)
    assert optimizer.optimize(req, target=target()).system_pin_action == "hit"


def test_disabled_optimizer_is_explicit_and_non_mutating(tmp_path, monkeypatch):
    monkeypatch.setenv("FROSTBYTE_BYOM_OPTIMIZE", "0")
    req = request()
    before = copy.deepcopy(req)
    opt = BYOMRequestOptimizer(tmp_path).optimize(req, target=target())
    assert req == before == opt.request
    assert opt.limitations == ["optimizer_disabled"]
    assert opt.wire_bytes == opt.raw_bytes


def test_expiry_prune_really_archives_old_output(tmp_path, monkeypatch):
    configure(tmp_path, model_condense_enabled=False)
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", "10")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_KEEP_TAIL_MSGS", "2")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_MIN_CHARS", "120")
    req = request()
    req["contents"] += [
        {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"cmd": "build"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {
            "output": "\n".join(f"build item {i} completed with detailed diagnostic output" for i in range(300))
        }}}]},
        {"role": "model", "parts": [{"text": "Build inspected."}]},
        {"role": "user", "parts": [{"text": "Now inspect the next issue"}]},
    ]
    optimizer = BYOMRequestOptimizer(tmp_path)
    t = target()
    with patch("frostbyte.byom.optimizer.time.time", return_value=100):
        optimizer.optimize(req, target=t)
    with patch("frostbyte.byom.optimizer.time.time", return_value=120):
        cold = optimizer.optimize(req, target=t)
    assert cold.expired_saved_chars > 0
    assert cold.wire_bytes < cold.raw_bytes
    assert not cold.stage_errors
    with patch("frostbyte.byom.optimizer.time.time", return_value=121):
        warm = optimizer.optimize(req, target=t)
    assert warm.expired_saved_chars == cold.expired_saved_chars
    assert warm.request == cold.request


@pytest.mark.parametrize("dialect", DIALECTS)
def test_minification_and_externalization_for_every_dialect(tmp_path, dialect):
    configure(tmp_path, minify_tool_schemas=True, externalize_large_responses=True,
              externalize_min_bytes=4096, externalize_preserve_latest=False)
    req = request()
    schema = {"type": "object", "required": ["path"], "properties": {
        "path": {"type": "string", "enum": ["A  B", "C"], "description": "Path " * 40}
    }}
    req["tools"] = [{"functionDeclarations": [{"name": "read_file", "description": "Reads a file. " * 40,
                                               "parameters": copy.deepcopy(schema)}]}]
    req["contents"] += [
        {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"path": "A  B"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {
            "output": "\n".join(f"item {i}: verbose file output for regression coverage" for i in range(300))
        }}}]},
    ]
    t = target(dialect)
    opt = BYOMRequestOptimizer(tmp_path).optimize(req, target=t)
    assert opt.stripped_chars > 0 and opt.externalized_saved_chars > 0
    assert opt.wire_bytes < opt.raw_bytes
    assert not opt.stage_errors
    params = opt.request["tools"][0]["functionDeclarations"][0]["parameters"]
    assert params["required"] == schema["required"]
    assert params["properties"]["path"]["enum"] == ["A  B", "C"]
    out = DIALECTS[dialect](opt.request, provider=t.provider, model=t.model, stream=False)
    assert "A  B" in json.dumps(out)
    assert out["tools"]


def test_externalize_preserve_latest_pins_raw_index_across_turns(tmp_path):
    """Turn 1 preserves latest large tool response raw; Turn 2 must NOT retroactively
    externalize Turn 1's message and bust the warm prompt cache."""
    configure(
        tmp_path,
        externalize_large_responses=True,
        externalize_min_bytes=4096,
        externalize_preserve_latest=True,
        model_condense_enabled=False,
    )
    big_payload_1 = "\n".join(f"line {i}: large tool output turn 1 payload" for i in range(250))
    big_payload_2 = "\n".join(f"line {i}: large tool output turn 2 payload" for i in range(250))
    req = request("ext-pin")
    req["contents"] += [
        {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"path": "a.py"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": big_payload_1}}}]},
    ]
    optimizer = BYOMRequestOptimizer(tmp_path)
    t = target("openai-compatible")

    opt1 = optimizer.optimize(req, target=t)
    assert opt1.externalized_count == 0
    assert "large tool output turn 1 payload" in json.dumps(opt1.request["contents"][2])
    assert opt1.sys_hash and opt1.session_key

    # Turn 2 adds a newer tool call + large response; msg[2] must remain raw (pinned)
    req["contents"] += [
        {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"path": "b.py"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": big_payload_2}}}]},
    ]
    opt2 = optimizer.optimize(req, target=t)
    assert opt2.externalized_count == 0
    assert opt2.request["contents"][2] == opt1.request["contents"][2]
    assert "large tool output turn 2 payload" in json.dumps(opt2.request["contents"][4])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_massive_latest_response_externalized_first_send_and_stable_after_reload(tmp_path, dialect):
    configure(tmp_path, externalize_large_responses=True, externalize_min_bytes=32768,
              externalize_preserve_latest=True, model_condense_enabled=False)
    huge = "\n".join(f"massive_{i:04d}: " + "M" * 90 for i in range(1200))
    assert len(huge.encode("utf-8")) > 80 * 1024
    req = request("massive-first-send")
    req["contents"] += [
        {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "probe"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": huge}}}]},
    ]
    original = copy.deepcopy(req)
    optimizer = BYOMRequestOptimizer(tmp_path)
    t = target(dialect)
    first = optimizer.optimize(req, target=t)
    assert first.externalized_count == 1
    assert first.externalized_saved_chars > 65536
    assert not first.stage_errors
    stub = first.request["contents"][2]
    assert "[frostbyte: archived in ContextStore source #" in json.dumps(stub)
    assert len(json.dumps(stub).encode("utf-8")) < 8192
    assert req == original
    entry = json.loads((tmp_path / "byom_sessions.json").read_text(encoding="utf-8"))[first.session_key]
    assert 2 not in entry.get("ext_preserved_indices", [])
    assert not any(pair[0] == 2 for pair in entry.get("ext_preserved_parts", []))

    req["contents"] += [{"role": "model", "parts": [{"text": "Done."}]},
                        {"role": "user", "parts": [{"text": "Continue"}]}]
    second = BYOMRequestOptimizer(tmp_path).optimize(req, target=t)
    assert second.externalized_count == 1
    assert not second.stage_errors
    assert second.request["contents"][2] == stub
    wire = DIALECTS[dialect](second.request, provider=t.provider, model=t.model, stream=False)
    assert huge not in json.dumps(wire)


def test_byom_raw_pins_persist_and_refresh_after_optimizer_reload(tmp_path):
    configure(tmp_path, externalize_large_responses=True, externalize_min_bytes=4096,
              externalize_preserve_latest=True, model_condense_enabled=False)
    req = request("persist-raw-pins")
    body = "\n".join(f"raw_{i:04d}: " + "P" * 60 for i in range(150))
    req["contents"] += [
        {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"path": "a.py"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": body}}}]},
    ]
    with patch("frostbyte.byom.optimizer.time.time", return_value=1800000000.0):
        first = BYOMRequestOptimizer(tmp_path).optimize(req, target=target())
    state_path = tmp_path / "byom_sessions.json"
    entry = json.loads(state_path.read_text(encoding="utf-8"))[first.session_key]
    assert entry["last_seen"] == 1800000000.0
    assert entry["ext_preserved_indices"] == [2]
    assert not entry.get("ext_preserved_parts")
    req["contents"] += [{"role": "model", "parts": [{"text": "Done."}]},
                        {"role": "user", "parts": [{"text": "Continue"}]}]
    with patch("frostbyte.byom.optimizer.time.time", return_value=1800000001.0):
        second = BYOMRequestOptimizer(tmp_path).optimize(req, target=target())
    refreshed = json.loads(state_path.read_text(encoding="utf-8"))[first.session_key]
    assert refreshed["last_seen"] == 1800000001.0
    assert refreshed["ext_preserved_indices"] == entry["ext_preserved_indices"]
    assert second.externalized_count == 0
    assert not first.stage_errors and not second.stage_errors
    assert second.request["contents"][2] == first.request["contents"][2]


def test_byom_batch_capped_parallel_parts_stay_archived_on_next_turn(tmp_path):
    """Part-level pinning keeps batch-capped siblings archived on Turn 2 (no cache bust / leak)."""
    configure(
        tmp_path,
        externalize_large_responses=True,
        externalize_min_bytes=20480,
        externalize_preserve_latest=True,
        model_condense_enabled=False,
    )
    p1 = "\n".join(f"alpha_{i:04d}: " + ("a" * 80) for i in range(280))  # ~26 KB
    p2 = "\n".join(f"beta_{i:04d}: " + ("b" * 80) for i in range(280))   # ~26 KB
    req = request("ext-part-pin")
    req["contents"] += [
        {"role": "model", "parts": [
            {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}},
            {"functionCall": {"name": "read_file", "args": {"path": "b.py"}}},
        ]},
        {"role": "user", "parts": [
            {"functionResponse": {"name": "read_file", "response": {"output": p1}}},
            {"functionResponse": {"name": "read_file", "response": {"output": p2}}},
        ]},
    ]
    optimizer = BYOMRequestOptimizer(tmp_path)
    t = target("openai-compatible")

    opt1 = optimizer.optimize(req, target=t)
    assert opt1.externalized_count == 1
    assert "[frostbyte: archived in ContextStore source #" in json.dumps(opt1.request["contents"][2])

    req["contents"] += [
        {"role": "model", "parts": [{"text": "Done."}]},
        {"role": "user", "parts": [{"text": "Continue"}]},
    ]
    opt2 = optimizer.optimize(req, target=t)
    assert opt2.externalized_count == 1
    assert opt2.request["contents"][2] == opt1.request["contents"][2]


def test_byom_native_only_falls_back_to_auto_compact_with_native_cap(tmp_path):
    """BYOM has no native Antigravity checkpoint, so native_only falls back to auto_compact."""
    configure(
        tmp_path,
        auto_compact=False,
        compactor_priority="native_only",
        native_checkpoint_max_tokens=80000,
        compact_min_chars=420000,
    )
    req = request("byom-native-fallback")
    optimizer = BYOMRequestOptimizer(tmp_path)
    t = target("openai-compatible")
    with patch.object(optimizer.rewriter, "apply", return_value={"skipped": True}) as rw:
        optimizer.optimize(req, target=t)
    assert rw.call_args.kwargs["auto_compact"] is True
    assert rw.call_args.kwargs["compact_min_chars"] == 240000


def test_byom_native_only_fallback_respects_high_native_cap_bounded_by_model_ctx(tmp_path):
    """High native_checkpoint_max_tokens must not be prematurely clamped to compact_min_chars."""
    configure(
        tmp_path,
        auto_compact=False,
        compactor_priority="native_only",
        native_checkpoint_max_tokens=512000,
        compact_min_chars=420000,
    )
    req = request("byom-native-high-cap")
    optimizer = BYOMRequestOptimizer(tmp_path)
    t = target("openai-compatible")
    t.model.context_window = 272000
    with patch.object(optimizer.rewriter, "apply", return_value={"skipped": True}) as rw:
        optimizer.optimize(req, target=t)
    assert rw.call_args.kwargs["auto_compact"] is True
    assert rw.call_args.kwargs["compact_min_chars"] == 272000 * 3


def test_byom_native_checkpoint_request_is_slimmed_and_skips_cache(tmp_path):
    """Native /compact checkpoint requests on BYOM must be slimmed and routed with skip_cache=True."""
    from frostbyte.byom.config import BYOMConfig
    from frostbyte.byom.router import ModelRouter
    from frostbyte.generation_shaper import is_native_checkpoint_request

    configure(tmp_path, frostshield_enabled=True, frostshield_checkpoint_preslim=True, frostshield_checkpoint_min_chars=20000)
    big_tool = "\n".join(f"log_line_{i:04d}: " + ("D" * 120) for i in range(60))
    contents = []
    for i in range(22):
        contents.append({"role": "user", "parts": [{"text": f"step {i}"}]})
        contents.append({"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "pytest"}}}]})
        contents.append({"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": big_tool}}}]})
    contents.append({
        "role": "user",
        "parts": [{"text": "You have been working on the task described above. Write a continuation summary and wrap your response in <summary></summary> tags."}],
    })
    req = {"systemInstruction": {"parts": [{"text": "sys"}]}, "contents": contents}
    assert is_native_checkpoint_request(req["contents"]) is True

    optimizer = BYOMRequestOptimizer(tmp_path)
    t = target("anthropic-messages")
    opt = optimizer.optimize(req, target=t)
    assert opt.turn_kind == "checkpoint"
    assert opt.mitm_rewritten is True
    assert opt.stage in {"checkpoint_slimmed", "checkpoint_compacted"}
    assert opt.wire_bytes < opt.raw_bytes

    cfg = BYOMConfig(enabled=True, providers=[t.provider])
    router = ModelRouter(cfg)
    planned = router.plan_targets(t.ref, req, is_compaction=True)
    assert planned and planned[0].skip_cache is True and planned[0].reason == "compaction"


def test_byom_post_compact_continuity_bundle_capture_inject_stability_and_isolation(tmp_path):
    """BYOM GPT/Claude /compact must capture & inject byte-stable Continuity Bundle + Epoch Memory."""
    from frostbyte.epoch_memory import has_injected_epoch_memory
    from frostbyte.post_compact_continuity import has_injected_continuity_bundle

    ws_a = str(tmp_path / "repoA")
    ws_b = str(tmp_path / "repoB")
    (tmp_path / "repoA").mkdir()
    (tmp_path / "repoB").mkdir()

    sys_a = (
        "System prompt\n"
        f"Command Working Directory: {ws_a}\n"
        "Conversation ID: byom-conv-12345\n"
    )
    sys_b = (
        "System prompt\n"
        f"Command Working Directory: {ws_b}\n"
        "Conversation ID: byom-conv-99999\n"
    )

    configure(
        tmp_path,
        frostshield_enabled=True,
        frostshield_ground_truth=True,
        post_compact_continuity_enabled=True,
        post_compact_bundle_max_chars=56000,
    )

    # 1. Pre-compact checkpoint request on BYOM GPT (captures Epoch Memory + Continuity Bundle)
    cp_contents = [
        {"role": "user", "parts": [{"text": "DECISIONS:\n- Keep KV prefix cache 100% stable on BYOM GPT.\n- Commit hash fe6bfd1 verified 65 passed.\n"}]},
        {"role": "model", "parts": [{"text": "Updated src/frostbyte/byom/optimizer.py with exact continuity capture."}]},
        {"role": "user", "parts": [{"text": "You have been working on the task described above. Write a continuation summary and wrap your response in <summary></summary> tags."}]},
    ]
    cp_req = {"systemInstruction": {"parts": [{"text": sys_a}]}, "contents": cp_contents}
    t = target("openai-responses")
    opt_cp = BYOMRequestOptimizer(tmp_path).optimize(cp_req, target=t)
    assert opt_cp.turn_kind == "checkpoint"

    # 2. Turn 1 post-compact on fresh BYOMRequestOptimizer (simulating restart) -> injects both blocks
    summary_text = (
        "<CONTEXT_SUMMARY>\n"
        "This summary was generated at 2026-12-29T00:25:00+07:00.\n"
        "# Previous Session Summary\n"
        "Worked on BYOM parity.\n"
        "</CONTEXT_SUMMARY>"
    )
    turn1_req = {
        "systemInstruction": {"parts": [{"text": sys_a}]},
        "contents": [
            {"role": "user", "parts": [{"text": summary_text}, {"text": "<USER_REQUEST>lanjut</USER_REQUEST>"}]},
        ],
    }
    opt1 = BYOMRequestOptimizer(tmp_path).optimize(turn1_req, target=t)
    msg0_t1 = opt1.request["contents"][0]["parts"][0]["text"]
    assert opt1.post_compact_chars > 0
    assert has_injected_epoch_memory(msg0_t1)
    assert has_injected_continuity_bundle(msg0_t1)
    epoch_end = msg0_t1.index("[/FROSTBYTE_EPOCH_MEMORY]")
    epoch_slice = msg0_t1[:epoch_end]
    assert "COMMIT HASHES:" in epoch_slice and "fe6bfd1" in epoch_slice
    assert "EXACT NUMBERS:" in epoch_slice and "65 passed" in epoch_slice
    assert "FILES:" in epoch_slice and "src/frostbyte/byom/optimizer.py" in epoch_slice

    # 3. Turn 2 & Turn 3 (including after restart) must keep contents[0] byte-identical via v2 pin
    turn2_req = {
        "systemInstruction": {"parts": [{"text": sys_a}]},
        "contents": [
            {"role": "user", "parts": [{"text": summary_text}, {"text": "<USER_REQUEST>lanjut</USER_REQUEST>"}]},
            {"role": "model", "parts": [{"text": "Siap, saya cek."}]},
            {"role": "user", "parts": [{"text": "Oke lanjutkan tes."}]},
        ],
    }
    opt2 = BYOMRequestOptimizer(tmp_path).optimize(turn2_req, target=t)
    assert opt2.request["contents"][0]["parts"][0]["text"] == msg0_t1

    # 4. Workspace isolation: repoB and empty CWD must fail-closed (zero leakage from repoA)
    other_ws_req = {
        "systemInstruction": {"parts": [{"text": sys_b}]},
        "contents": [{"role": "user", "parts": [{"text": summary_text}]}],
    }
    opt_b = BYOMRequestOptimizer(tmp_path).optimize(other_ws_req, target=t)
    assert opt_b.post_compact_chars == 0
    assert opt_b.request["contents"][0]["parts"][0]["text"] == summary_text

    no_cwd_req = {
        "systemInstruction": {"parts": [{"text": "System prompt without workspace"}]},
        "contents": [{"role": "user", "parts": [{"text": summary_text}]}],
    }
    opt_no_cwd = BYOMRequestOptimizer(tmp_path).optimize(no_cwd_req, target=t)
    assert opt_no_cwd.post_compact_chars == 0
    assert opt_no_cwd.request["contents"][0]["parts"][0]["text"] == summary_text


def test_post_compact_cross_process_pin_merge_and_cross_tab_isolation(tmp_path):
    """MitmPipeline and BYOMRequestOptimizer must never clobber each other's pins or leak across tabs in the same repo."""
    from frostbyte.mitm_pipeline import MitmPipeline

    ws = str(tmp_path / "shared_repo")
    (tmp_path / "shared_repo").mkdir()
    configure(
        tmp_path,
        frostshield_enabled=True,
        frostshield_ground_truth=True,
        post_compact_continuity_enabled=True,
        post_compact_bundle_max_chars=56000,
    )

    sys_gpt = f"System prompt\nCommand Working Directory: {ws}\nConversation ID: tab-gpt-bbb\n"

    # Simulate two separate OS processes instantiated BEFORE either writes to disk
    pipe = MitmPipeline(tmp_path)
    byom_opt = BYOMRequestOptimizer(tmp_path)
    t = target("openai-responses")

    # 1. Tab Gemini compacts via MitmPipeline
    gem_cp = [
        {"role": "user", "parts": [{"text": "DECISIONS:\n- Gemini tab secret alpha_111.\n"}]},
        {"role": "model", "parts": [{"text": "Updated alpha.py"}]},
        {"role": "user", "parts": [{"text": "Write a continuation summary and wrap your response in <summary></summary> tags."}]},
    ]
    pipe._capture_native_checkpoint_epoch_memory(
        gem_cp, fb_sid="tab-gemini-aaa", truth_key="tab-gemini-aaa", request_cwd=ws,
        method="POST", host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent",
    )
    pipe._capture_native_checkpoint_continuity(
        gem_cp, fb_sid="tab-gemini-aaa", truth_key="tab-gemini-aaa", request_cwd=ws,
        ground_truth_block="", method="POST", host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent",
    )

    # 2. Tab GPT (different Conversation ID in SAME repo, has NOT compacted yet) must NOT receive Gemini's bundle!
    gpt_summary = "<CONTEXT_SUMMARY>\nThis summary was generated at 2026-12-29T00:16:00+07:00.\nGPT own summary.\n</CONTEXT_SUMMARY>"
    gpt_pre = byom_opt.optimize(
        {"systemInstruction": {"parts": [{"text": sys_gpt}]}, "contents": [{"role": "user", "parts": [{"text": gpt_summary}]}]},
        target=t,
    )
    assert gpt_pre.post_compact_chars == 0
    assert "alpha_111" not in gpt_pre.request["contents"][0]["parts"][0]["text"]

    # 3. Tab GPT runs its OWN /compact -> then gets its own bundle + writes GPT's v2 pin
    gpt_cp = [
        {"role": "user", "parts": [{"text": "DECISIONS:\n- GPT tab secret beta_222.\n- Commit deadbeef12 verified 125 passed.\n"}]},
        {"role": "model", "parts": [{"text": "Updated beta.py"}]},
        {"role": "user", "parts": [{"text": "Write a continuation summary and wrap your response in <summary></summary> tags."}]},
    ]
    byom_opt.optimize({"systemInstruction": {"parts": [{"text": sys_gpt}]}, "contents": gpt_cp}, target=t)
    gpt_t1 = byom_opt.optimize(
        {"systemInstruction": {"parts": [{"text": sys_gpt}]}, "contents": [{"role": "user", "parts": [{"text": gpt_summary}]}]},
        target=t,
    )
    assert gpt_t1.post_compact_chars > 0
    gpt_text = gpt_t1.request["contents"][0]["parts"][0]["text"]
    assert "beta_222" in gpt_text and "alpha_111" not in gpt_text

    # 4. Now MitmPipeline (stale startup instance in separate process) injects & saves Gemini's v2 pin
    gem_summary = "<CONTEXT_SUMMARY>\nThis summary was generated at 2026-12-29T00:33:00+07:00.\nGemini own summary.\n</CONTEXT_SUMMARY>"
    gem_contents = [{"role": "user", "parts": [{"text": gem_summary}]}]
    assert pipe._apply_native_compact_epoch_memory(
        gem_contents, fb_sid="tab-gemini-aaa", truth_key="tab-gemini-aaa", request_cwd=ws,
        method="POST", host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent",
    )
    assert "alpha_111" in gem_contents[0]["parts"][0]["text"]
    assert "beta_222" not in gem_contents[0]["parts"][0]["text"]

    # 5. BOTH v2 pins (GPT + Gemini) must coexist on disk — MitmPipeline must NOT have clobbered GPT's pin!
    pins_on_disk = json.loads((tmp_path / "native_cp_pins.json").read_text(encoding="utf-8"))
    assert len(pins_on_disk) == 2
    joined = "\n".join(pins_on_disk.values())
    assert "beta_222" in joined and "alpha_111" in joined


def test_byom_prompt_polish_applies_pins_and_skips_helper(tmp_path, monkeypatch):
    """BYOM optimizer gets Auto Prompt Polish (append-only, byte-stable, logged, skipped for helpers)."""
    monkeypatch.delenv("FROSTBYTE_PROMPT_IMPROVE", raising=False)
    configure(tmp_path, prompt_improve_mode="auto", prompt_improve_model="gemini-3.5-flash-lite")
    optimizer = BYOMRequestOptimizer(tmp_path)
    t = target("openai-responses")
    user_txt = "<USER_REQUEST>\nkenapa promt di byom selalu gagal dengan eror aneh?\n</USER_REQUEST>"
    req = {"systemInstruction": {"parts": [{"text": "sys"}]}, "contents": [{"role": "user", "parts": [{"text": user_txt}]}]}

    fake_helper_resp = {
        "text": json.dumps({
            "needs_polish": True,
            "polished": "Kenapa prompt di BYOM selalu gagal dengan error aneh?",
            "typo_fixes": ["promt -> prompt", "eror -> error"],
        }),
        "prompt_tokens": 30,
        "output_tokens": 18,
        "latency_ms": 42,
        "model": "gemini-3.5-flash-lite",
    }

    with patch("frostbyte.prompt_improve.call_prompt_polish_helper", return_value=fake_helper_resp) as helper_mock:
        opt1 = optimizer.optimize(req, target=t)
        assert opt1.prompt_polished is True
        assert helper_mock.call_count == 1
        out_parts = opt1.request["contents"][0]["parts"]
        assert any("[FROSTBYTE_PROMPT_IMPROVE]" in p.get("text", "") for p in out_parts)
        assert any("Kenapa prompt di BYOM selalu gagal dengan error aneh?" in p.get("text", "") for p in out_parts)

        # Turn 2: exact pinned bytes re-applied to Turn 1 without calling helper again!
        req2 = {
            "systemInstruction": {"parts": [{"text": "sys"}]},
            "contents": [
                {"role": "user", "parts": [{"text": user_txt}]},
                {"role": "model", "parts": [{"text": "Checked."}]},
                {"role": "user", "parts": [{"text": "<USER_REQUEST>\nok\n</USER_REQUEST>"}]},
            ],
        }
        opt2 = optimizer.optimize(req2, target=t)
        assert opt2.request["contents"][0]["parts"] == out_parts
        assert helper_mock.call_count == 1

        # Helper requests (X-FrostByte-Helper: 1) must NEVER run Prompt Polish recursively!
        req_helper = {"systemInstruction": {"parts": [{"text": "sys"}]}, "contents": [{"role": "user", "parts": [{"text": "promt typo eror"}]}]}
        opt_h = optimizer.optimize(req_helper, target=t, is_helper=True)
        assert opt_h.prompt_polished is False
        assert helper_mock.call_count == 1

    log_lines = (tmp_path / "prompt_improve_log.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(log_lines) == 1
    assert json.loads(log_lines[0])["source"] == f"byom:{t.ref}"


def test_byom_headshot_fallback_injects_once_and_skips_when_hook_present_or_helper(tmp_path, monkeypatch):
    """Direct BYOM sessions get Head-Shot Target Pack fallback; Antigravity hook injection is never duplicated."""
    from frostbyte.headshot import HeadshotPack

    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_BYOM_HEADSHOT", "1")
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "demo.py").write_text("def hello():\n    return 1\n", encoding="utf-8")

    fake_pack = HeadshotPack(
        source="ast",
        targets=[{"path": "demo.py", "start_line": 1, "end_line": 2, "qualname": "hello"}],
        rendered="[FrostByte Head-Shot Target Pack | source=ast | targets=1]\nTARGETS [VERIFIED]:\n- demo.py::hello (L1-L2)",
    )
    sys_with_ws = f"Active Workspaces:\n- {ws}\nConversation ID: byom-hs-1\n"
    optimizer = BYOMRequestOptimizer(tmp_path)
    t = target("openai-responses")

    with patch("frostbyte.headshot.build_headshot_pack", return_value=fake_pack) as hs_mock:
        # 1. Direct BYOM request (no hook pack present) -> injects & pins Head-Shot pack
        req1 = {
            "systemInstruction": {"parts": [{"text": sys_with_ws}]},
            "contents": [{"role": "user", "parts": [{"text": "<USER_REQUEST>\nInspect demo.py hello\n</USER_REQUEST>"}]}],
        }
        opt1 = optimizer.optimize(req1, target=t)
        assert opt1.headshot_injected is True
        assert hs_mock.call_count == 1
        t1_parts = opt1.request["contents"][0]["parts"]
        assert any("[FrostByte Head-Shot Target Pack" in p.get("text", "") for p in t1_parts)

        # 2. Turn 2 with Antigravity PreInvocation hook ALREADY injecting pack -> NO duplicate call!
        req2 = {
            "systemInstruction": {"parts": [{"text": sys_with_ws}]},
            "contents": [
                {"role": "user", "parts": [{"text": "<USER_REQUEST>\nInspect demo.py hello\n</USER_REQUEST>"}]},
                {"role": "model", "parts": [{"text": "Done."}]},
                {"role": "user", "parts": [{"text": "<USER_REQUEST>\nNext check demo.py\n</USER_REQUEST>"}]},
                {"role": "user", "parts": [{"text": "<SYSTEM_MESSAGE>\n[FrostByte Head-Shot Target Pack | source=ast | targets=1]\n</SYSTEM_MESSAGE>"}]},
            ],
        }
        opt2 = optimizer.optimize(req2, target=t)
        assert opt2.request["contents"][0]["parts"] == t1_parts
        assert hs_mock.call_count == 1

        # 3. Helper call (is_helper=True) -> never recurses into Head-Shot
        req_h = {
            "systemInstruction": {"parts": [{"text": sys_with_ws}]},
            "contents": [{"role": "user", "parts": [{"text": "<USER_REQUEST>\nInspect demo.py\n</USER_REQUEST>"}]}],
        }
        opt_h = optimizer.optimize(req_h, target=t, is_helper=True)
        assert opt_h.headshot_injected is False
        assert hs_mock.call_count == 1


def test_call_prompt_polish_helper_uses_quota_auth_for_non_google_or_byom_upstream(tmp_path):
    """Non-Google upstreams (chatgpt.com/codex) or empty BYOM url must resolve quota_auth.json instead of 400ing chatgpt.com."""
    from frostbyte.prompt_improve import call_prompt_polish_helper

    (tmp_path / "quota_auth.json").write_text(
        json.dumps({
            "authorization": "Bearer fake-google-tok",
            "host": "daily-cloudcode-pa.googleapis.com",
            "project": "demo-proj",
            "user_agent": "antigravity/hub/1.0",
        }),
        encoding="utf-8",
    )

    captured_urls = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({
                "response": {
                    "candidates": [{"content": {"parts": [{"text": '{"needs_polish": false, "polished": "", "changes": []}'}]}}],
                    "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
                }
            }).encode("utf-8")

    class _FakeOpener:
        def open(self, req, timeout=None):
            captured_urls.append(req.full_url)
            return _FakeResp()

    with patch("urllib.request.build_opener", return_value=_FakeOpener()):
        out1 = call_prompt_polish_helper(
            "test prompt",
            upstream_url="https://chatgpt.com/backend-api/codex/responses",
            mitm_dir=tmp_path,
        )
        out2 = call_prompt_polish_helper(
            "test prompt",
            upstream_url="",
            mitm_dir=tmp_path,
        )
    assert len(captured_urls) == 2
    assert all("daily-cloudcode-pa.googleapis.com" in u for u in captured_urls)
    assert all("chatgpt.com" not in u for u in captured_urls)
    assert out1["prompt_tokens"] == 10 and out2["output_tokens"] == 5


