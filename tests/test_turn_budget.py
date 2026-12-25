import copy
import json

from frostbyte.context_store import ContextStore
from frostbyte.turn_budget import budget_new_tool_batch
from frostbyte.mitm_summarizer import PrefixRewriter
from frostbyte.mitm_summarizer import FrozenPrefixStore


def batch(name="fb_batch_search", count=4):
    return [{"role": "user", "parts": [{"functionResponse": {"name": name, "id": str(i), "response": {"text": f"needle_{i}\n" + "evidence\n" * 900}}} for i in range(count)]}]


def test_archives_verbatim_and_preserves_protocol(tmp_path):
    store = ContextStore(tmp_path / "ctx.db")
    raw = batch()
    original = copy.deepcopy(raw)
    out, changed, _, _ = budget_new_tool_batch(raw, start=0, store=store)
    assert changed and raw == original
    assert len(json.dumps(out).encode()) < 16000
    for before, after in zip(raw[0]["parts"], out[0]["parts"]):
        assert before["functionResponse"]["id"] == after["functionResponse"]["id"]
        resp = after["functionResponse"]["response"]
        if resp.get("partial"):
            archived = store.read_lines(resp["source_id"], start_line=1, end_line=10000)
            recovered = "\n".join(line.split(": ", 1)[1] for line in archived["lines"])
            assert recovered == json.dumps(before["functionResponse"]["response"], ensure_ascii=False, separators=(",", ":"))


def test_precision_signed_error_and_history_exempt(tmp_path):
    store = ContextStore(tmp_path / "ctx.db")
    for name in ("read_file", "fb_read_slices", "run_command", "fb_diagnose", "unknown"):
        raw = batch(name)
        assert budget_new_tool_batch(raw, start=0, store=store)[0] is raw
    raw = batch()
    for p in raw[0]["parts"]:
        p["thoughtSignature"] = "signed"
    assert budget_new_tool_batch(raw, start=0, store=store)[0] is raw
    raw = batch()
    for p in raw[0]["parts"]:
        p["functionResponse"]["response"]["error"] = "important failure"
    assert budget_new_tool_batch(raw, start=0, store=store)[0] is raw
    raw = batch()
    assert budget_new_tool_batch(raw, start=1, store=store)[0] is raw


def test_archive_failure_keeps_original():
    class Broken:
        def index_text(self, *a, **kw):
            raise OSError("disk full")
    raw = batch()
    assert budget_new_tool_batch(raw, start=0, store=Broken())[0] is raw


def test_frozen_retry_append_and_restart(tmp_path):
    ctx = ContextStore(tmp_path / "ctx.db")
    path = tmp_path / "tail.json"
    def rewriter():
        return PrefixRewriter(FrozenPrefixStore(tmp_path / "prefix.json"), context_store=ctx, tail_store_path=path,
                              tail_eager_min_chars=0, presend_condense_min_chars=0, tail_read_dedup=False)
    rw = rewriter()
    raw = batch()
    first = rw._apply_tail_transforms(raw, start=0, session_key="test")[0]
    assert first != raw
    assert rw._apply_tail_transforms(raw, start=0, session_key="test")[0] == first
    extended = raw + [{"role": "model", "parts": [{"text": "continue"}]}] + batch()
    assert rw._apply_tail_transforms(extended, start=0, session_key="test")[0][:1] == first
    assert rewriter()._apply_tail_transforms(raw, start=0, session_key="test")[0] == first


def test_wrapped_mcp_without_ids_and_precision_exemption(tmp_path):
    store = ContextStore(tmp_path / "ctx.db")
    calls = {"role": "model", "parts": [
        {"functionCall": {"name": "call_mcp_tool", "args": {"ToolName": "fb_batch_search"}}},
        {"functionCall": {"name": "call_mcp_tool", "args": {"ToolName": "fb_read_slices"}}},
    ]}
    responses = batch(count=2)[0]
    for p in responses["parts"]:
        p["functionResponse"].pop("id")
        p["functionResponse"]["name"] = "call_mcp_tool"
    raw = [calls, responses]
    out, changed, _, _ = budget_new_tool_batch(raw, start=1, store=store, max_bytes=9000)
    assert changed
    assert out[1]["parts"][0]["functionResponse"]["response"]["partial"]
    assert out[1]["parts"][1] == raw[1]["parts"][1]
