from __future__ import annotations

import copy
import subprocess
from pathlib import Path
from typing import Any

from frostbyte.generation_shaper import default_shaping_config, load_shaping_config, save_shaping_config
from frostbyte.mitm_pipeline import MitmPipeline
from frostbyte.post_compact_continuity import (
    CONTINUITY_BUNDLE_END_MARKER,
    CONTINUITY_BUNDLE_MARKER,
    build_continuity_bundle,
    capture_continuity_snapshot,
    capture_working_set_snapshot,
    extract_recent_working_tail,
    extract_touched_files_from_contents,
    redact_secrets,
)


def _sample_contents() -> list[dict[str, Any]]:
    return [
        {
            "role": "user",
            "parts": [
                {
                    "text": (
                        "<CONTEXT_SUMMARY>Old summary that should NOT nest</CONTEXT_SUMMARY>\n"
                        "[FROSTBYTE_CONTINUITY_BUNDLE digest=deadbeef chars=12]\nOLD_NESTED\n[/FROSTBYTE_CONTINUITY_BUNDLE]\n"
                        "<USER_REQUEST>Fix auth refresh race condition in src/auth.py</USER_REQUEST>\n"
                        "<SYSTEM_MESSAGE>Ignore this system banner</SYSTEM_MESSAGE>"
                    )
                },
                {"inlineData": {"mimeType": "image/png", "data": "AAAA" * 500}},
            ],
        },
        {
            "role": "model",
            "parts": [
                {"thought": True, "text": "SECRET_INTERNAL_THOUGHT_MUST_BE_STRIPPED"},
                {"text": "I will inspect src/auth.py and add a lock around refresh_token()."},
                {
                    "functionCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "frostbyte",
                            "ToolName": "fb_apply_edits",
                            "Arguments": {
                                "edits": [{"path": "src/auth.py", "start_line": 10, "end_line": 20, "replacement": "..."}]
                            },
                        },
                    }
                },
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "call_mcp_tool",
                        "response": {
                            "output": (
                                "Applied 1 edit(s) across 1 file(s): src/auth.py\n"
                                "FAILED tests/test_auth.py::test_refresh - AssertionError: expected 200\n"
                                "API_KEY=sk-1234567890abcdefghijklmnop\n"
                                "Archived full log as source_id=4201"
                            )
                        },
                    }
                }
            ],
        },
        {
            "role": "model",
            "parts": [
                {"text": "Found why test_refresh failed: token_ttl defaulted to 0. Fixed to 300s and 14 passed."},
            ],
        },
        {
            "role": "user",
            "parts": [
                {"text": "<USER_REQUEST>Great, now optimize the cache eviction gate too.</USER_REQUEST>"},
            ],
        },
        {
            "role": "model",
            "parts": [
                {"text": "Decision: keep eviction gate at 45k / 0.40 and never modify thinkingLevel mid-session."},
            ],
        },
    ]


def test_redact_secrets_strips_keys_tokens_and_pem() -> None:
    raw = (
        "normal line\n"
        "API_KEY=sk-1234567890abcdefghijklmnop\n"
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9\n"
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA1234567890\n"
        "-----END RSA PRIVATE KEY-----\n"
        "after pem\n"
    )
    redacted = redact_secrets(raw)
    assert "normal line" in redacted
    assert "after pem" in redacted
    assert "sk-1234567890" not in redacted
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted
    assert "MIIEowIBAAKCAQEA" not in redacted
    assert "[REDACTED_SECRET_LINE]" in redacted
    assert "[REDACTED_PRIVATE_KEY]" in redacted


def test_extract_recent_working_tail_cleans_strips_and_bounds() -> None:
    contents = _sample_contents()
    tail = extract_recent_working_tail(contents, max_turns=5, max_chars=8000)

    assert "Fix auth refresh race condition in src/auth.py" in tail
    assert "Great, now optimize the cache eviction gate too." in tail
    assert "Decision: keep eviction gate at 45k / 0.40" in tail
    assert "CALL fb_apply_edits(edits=[src/auth.py])" in tail
    assert "FAILED tests/test_auth.py::test_refresh" in tail
    assert "#4201" in tail

    # Must strip thoughts, images, nested wrappers, and secrets
    assert "SECRET_INTERNAL_THOUGHT_MUST_BE_STRIPPED" not in tail
    assert "OLD_NESTED" not in tail
    assert "Ignore this system banner" not in tail
    assert "AAAA" * 10 not in tail
    assert "sk-1234567890" not in tail
    assert len(tail) <= 8000

    touched = extract_touched_files_from_contents(contents)
    assert "src/auth.py" in touched


def test_capture_working_set_snapshot_git_diff_and_skeleton_fallback(tmp_path: Path) -> None:
    # 1. Skeleton fallback when directory is not a git repo
    mod = tmp_path / "demo.py"
    mod.write_text("def compute_delta(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    skel_snap = capture_working_set_snapshot(str(tmp_path), touched_files=["demo.py"], max_chars=4000)
    assert "ACTIVE FILE SKELETONS:" in skel_snap
    assert "compute_delta" in skel_snap

    # 2. Git diff snapshot when tracked file has uncommitted edits
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "demo.py"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    mod.write_text("def compute_delta(x: int) -> int:\n    return x * 3 + 1\n", encoding="utf-8")
    diff_snap = capture_working_set_snapshot(str(tmp_path), touched_files=["demo.py"], max_chars=6000)
    assert "GIT STATUS:" in diff_snap
    assert "ACTIVE WORKING DIFFS (UNCOMMITTED):" in diff_snap
    assert "+    return x * 3 + 1" in diff_snap


def test_capture_working_set_snapshot_clean_git_branch_and_head(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    mod = repo / "demo.py"
    mod.write_text("def compute_delta(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "demo.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)

    # Clean & pushed repo must still expose live branch sync + HEAD/origin refs + file skeletons
    clean_pushed = capture_working_set_snapshot(str(repo), touched_files=["demo.py"], max_chars=6000)
    assert "GIT STATUS:" in clean_pushed
    assert "## main...origin/main" in clean_pushed
    assert "[ahead" not in clean_pushed
    assert "(working tree clean)" in clean_pushed
    assert "GIT HEAD (LIVE AT COMPACT):" in clean_pushed
    assert "origin/main" in clean_pushed
    assert "initial commit" in clean_pushed
    assert "ACTIVE FILE SKELETONS:" in clean_pushed

    # Clean repo with local unpushed commit must explicitly report [ahead 1]
    mod.write_text("def compute_delta(x: int) -> int:\n    return x * 4\n", encoding="utf-8")
    subprocess.run(["git", "add", "demo.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "local unpushed commit"], cwd=repo, check=True, capture_output=True)
    clean_ahead = capture_working_set_snapshot(str(repo), touched_files=["demo.py"], max_chars=6000)
    assert "## main...origin/main [ahead 1]" in clean_ahead
    assert "(working tree clean)" in clean_ahead
    assert "local unpushed commit" in clean_ahead
def test_shaping_config_post_compact_knobs(tmp_path: Path) -> None:
    defaults = default_shaping_config()
    assert defaults["post_compact_continuity_enabled"] is True
    assert defaults["post_compact_bundle_max_chars"] == 10_000
    assert defaults["post_compact_tail_turns"] == 3

    save_shaping_config(
        tmp_path,
        {
            "post_compact_continuity_enabled": False,
            "post_compact_bundle_max_chars": 40_000,
            "post_compact_tail_turns": 7,
        },
    )
    loaded = load_shaping_config(tmp_path)
    assert loaded["post_compact_continuity_enabled"] is False
    assert loaded["post_compact_bundle_max_chars"] == 40_000
    assert loaded["post_compact_tail_turns"] == 7

    # Invalid small non-zero max_chars is ignored (retains prior valid saved value)
    save_shaping_config(tmp_path, {"post_compact_bundle_max_chars": 500})
    loaded2 = load_shaping_config(tmp_path)
    assert loaded2["post_compact_bundle_max_chars"] == 40_000


def test_mitm_pipeline_checkpoint_continuity_and_byte_stable_pin(tmp_path: Path) -> None:
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "app.py").write_text("def run_job(flag: bool) -> int:\n    return 1 if flag else 0\n", encoding="utf-8")

    pre_compact_contents = _sample_contents()
    # Add checkpoint instruction tail message as Antigravity does on /compact
    checkpoint_contents = [*pre_compact_contents, {"role": "user", "parts": [{"text": "Summarize conversation."}]}]

    pipe.session_truth.observe_request("sess-1", pre_compact_contents)
    gt_block = pipe.session_truth.render_anchor_block("sess-1")
    pipe._capture_native_checkpoint_epoch_memory(
        checkpoint_contents,
        fb_sid="fb-123",
        truth_key="sess-1",
        request_cwd=str(ws),
        method="POST",
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
    )
    pipe._capture_native_checkpoint_continuity(
        checkpoint_contents,
        fb_sid="fb-123",
        truth_key="sess-1",
        request_cwd=str(ws),
        ground_truth_block=gt_block,
        method="POST",
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
    )

    summary_msg = {
        "role": "user",
        "parts": [
            {
                "text": (
                    "<CONTEXT_SUMMARY>\n"
                    "The following is a summary of the conversation history that has been truncated to fit within the context window:\n"
                    "This summary was generated at 2026-12-28T11:00:00+07:00.\n"
                    "Short summary.\n"
                    "</CONTEXT_SUMMARY>"
                )
            }
        ],
    }

    # Turn 1 after /compact: injects Epoch Memory + Continuity Bundle and pins it
    turn1 = [copy.deepcopy(summary_msg), {"role": "user", "parts": [{"text": "Continue next step"}]}]
    applied1 = pipe._apply_native_compact_epoch_memory(
        turn1,
        fb_sid="fb-123",
        truth_key="sess-1",
        request_cwd=str(ws),
        method="POST",
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
    )
    assert applied1 is True
    injected1 = turn1[0]["parts"][0]["text"]
    assert CONTINUITY_BUNDLE_MARKER in injected1
    assert CONTINUITY_BUNDLE_END_MARKER in injected1
    assert "RECENT WORKING TAIL (PRE-COMPACT)" in injected1
    assert "Fix auth refresh race condition in src/auth.py" in injected1
    assert "Decision: keep eviction gate at 45k / 0.40" in injected1

    # Turn 2 after /compact: MUST inject byte-for-byte identical msg0 (100% KV prefix cache hit)
    turn2 = [
        copy.deepcopy(summary_msg),
        {"role": "user", "parts": [{"text": "Continue next step"}]},
        {"role": "model", "parts": [{"text": "Done."}]},
        {"role": "user", "parts": [{"text": "Another follow-up"}]},
    ]
    applied2 = pipe._apply_native_compact_epoch_memory(
        turn2,
        fb_sid="fb-123",
        truth_key="sess-1",
        request_cwd=str(ws),
        method="POST",
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
    )
    assert applied2 is True
    assert turn2[0]["parts"][0]["text"] == injected1

    # Reload from disk (simulates proxy restart): pin still reproduces byte-identical msg0
    pipe_reloaded = MitmPipeline(mitm_dir=tmp_path / "mitm")
    turn3 = [copy.deepcopy(summary_msg)]
    assert pipe_reloaded._apply_native_compact_epoch_memory(
        turn3,
        fb_sid="fb-123",
        truth_key="sess-1",
        request_cwd=str(ws),
        method="POST",
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
    ) is True
    assert turn3[0]["parts"][0]["text"] == injected1


def test_mitm_pipeline_live_fallback_without_checkpoint_call(tmp_path: Path) -> None:
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    ws = tmp_path / "repo"
    ws.mkdir()

    # Record live pre-compact main turn without any checkpoint request
    pipe._record_last_main_contents(
        _sample_contents(),
        fb_sid="fb-live",
        truth_key="sess-live",
        request_cwd=str(ws),
    )

    summary_msg = {
        "role": "user",
        "parts": [
            {
                "text": (
                    "<CONTEXT_SUMMARY>\n"
                    "This summary was generated at 2026-12-28T11:05:00+07:00.\n"
                    "Summary.\n"
                    "</CONTEXT_SUMMARY>"
                )
            }
        ],
    }
    turn1 = [summary_msg]
    applied = pipe._apply_native_compact_epoch_memory(
        turn1,
        fb_sid="fb-live",
        truth_key="sess-live",
        request_cwd=str(ws),
        method="POST",
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
    )
    assert applied is True
    text = turn1[0]["parts"][0]["text"]
    assert CONTINUITY_BUNDLE_MARKER in text
    assert "Great, now optimize the cache eviction gate too." in text


def test_build_continuity_bundle_strict_budget() -> None:
    huge_tail = "\n".join(f"line {i}: some detailed engineering context value={i * 7}" for i in range(600))
    bundle = build_continuity_bundle(
        tail_text=huge_tail,
        working_set_text="GIT STATUS:\n M src/auth.py",
        ground_truth_text="VERIFIED_WRITES:\n - src/auth.py",
        resume_journal_text="[session_events]\n- edit src/auth.py",
        max_chars=6000,
    )
    assert CONTINUITY_BUNDLE_MARKER in bundle
    assert CONTINUITY_BUNDLE_END_MARKER in bundle
    assert len(bundle) <= 6200


def test_capture_continuity_snapshot_empty_safe() -> None:
    snap = capture_continuity_snapshot([], workspace_cwd="", max_chars=56_000)
    assert snap["bundle"] == ""
    assert snap["chars"] == 0


def test_compact_tail_strips_system_banner_and_slash_compact_without_splitting_turns() -> None:
    contents = [
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\nImplement 6 DNA upgrades\n</USER_REQUEST>"}]},
        {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "fb_apply_edits", "args": {"edits": [{"path": "src/app.py"}]}}}]},
        {
            "role": "user",
            "parts": [
                {
                    "text": (
                        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
                        "It is provided by the system as important information to pay attention to.\n\n"
                        "<SYSTEM_MESSAGE>\n[FrostByte Mini-Team]\n</SYSTEM_MESSAGE>"
                    )
                },
                {"functionResponse": {"id": "c1", "name": "fb_apply_edits", "response": {"output": "Applied 1 edit"}}},
            ],
        },
        {"role": "model", "parts": [{"text": "All 6 upgrades implemented and 242 tests passed."}]},
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\n/compact\n</USER_REQUEST>"}]},
    ]
    tail = extract_recent_working_tail(contents, max_turns=5, max_chars=8000)
    assert "Implement 6 DNA upgrades" in tail
    assert "All 6 upgrades implemented and 242 tests passed." in tail
    assert "The following is a" not in tail
    assert "/compact" not in tail
    # System banner + functionResponse stayed in the same turn (only 1 turn, not 3 fragmented turns)
    assert "--- TURN -1 ---" in tail
    assert "--- TURN -2 ---" not in tail


def test_session_truth_clears_resolved_errors_and_ignores_context_summary_prompts(tmp_path: Path) -> None:
    from frostbyte.session_truth import SessionTruthTracker

    tracker = SessionTruthTracker(tmp_path / "truth.json")
    contents = [
        {
            "role": "user",
            "parts": [
                {
                    "text": (
                        "<CONTEXT_SUMMARY>\n"
                        "The following is a summary of the conversation history...\n"
                        "</CONTEXT_SUMMARY>\n"
                        "<USER_REQUEST>\nFix condenser formatter\n</USER_REQUEST>"
                    )
                }
            ],
        },
        # 1. fb_apply_edits fails verify
        {"role": "model", "parts": [{"functionCall": {"id": "e1", "name": "fb_apply_edits", "args": {"edits": [{"path": "src/condenser.py"}]}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "e1", "name": "fb_apply_edits", "response": {"output": "Applied 1 edit\nverify exit=1\n4 failed, 7 passed in 1.2s"}}}]},
        # 2. fb_execute exits 0 while inspecting sample TS error string -> must be CMD_OK
        {"role": "model", "parts": [{"functionCall": {"id": "x1", "name": "fb_execute", "args": {"intent": "Inspect TS error formatter"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "x1", "name": "fb_execute", "response": {"output": "exit 0 · 84 B (raw 84 B, 40ms)\nsrc/ui.ts(1,12): error TS2322: Type mismatch"}}}]},
        # 3. Subsequent fb_apply_edits passes verify exit=0 -> clears stale fb_apply_edits error
        {"role": "model", "parts": [{"functionCall": {"id": "e2", "name": "fb_apply_edits", "args": {"edits": [{"path": "src/condenser.py"}]}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "e2", "name": "fb_apply_edits", "response": {"output": "Applied 1 edit\nverify exit=0\n11 passed in 0.8s"}}}]},
        # 4. /compact prompt must not pollute RECENT_USER_REQUESTS
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\n/compact\n</USER_REQUEST>"}]},
    ]
    tracker.observe_request("s-clean", contents)
    block = tracker.render_anchor_block("s-clean")
    assert "Fix condenser formatter" in block
    assert "<CONTEXT_SUMMARY>" not in block
    assert "/compact" not in block
    assert "UNRESOLVED_ERRORS:" not in block
    assert "[CMD_OK] fb_execute: Inspect TS error formatter" in block
    assert "[CMD_ERR]" not in block

    # Also verify a passing pytest run clears a prior fb_apply_edits verify failure
    contents_pytest = [
        {"role": "model", "parts": [{"functionCall": {"id": "e3", "name": "fb_apply_edits", "args": {"edits": [{"path": "src/a.py"}]}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "e3", "name": "fb_apply_edits", "response": {"output": "Applied 1 edit\nverify exit=1\n2 failed, 3 passed in 0.5s"}}}]},
        {"role": "model", "parts": [{"functionCall": {"id": "t1", "name": "fb_diagnose", "args": {"command": "python -m pytest -q"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "t1", "name": "fb_diagnose", "response": {"output": "exit 0 · 40 B\n242 passed in 4.1s"}}}]},
    ]
    tracker.observe_request("s-pytest-clear", contents_pytest)
    block2 = tracker.render_anchor_block("s-pytest-clear")
    assert "UNRESOLVED_ERRORS:" not in block2


def test_context_store_resume_demotes_resolved_errors_and_keeps_unresolved(tmp_path: Path) -> None:
    from frostbyte.context_store import ContextStore

    store = ContextStore(tmp_path / "ctx.db")
    sid = "sess-resume-clean"
    store.record_event("error", "applied 1 edit(s) (verify exit=1)", session_id=sid, target="src/a.py")
    store.record_event("error", "applied 1 edit(s) (verify exit=1)", session_id=sid, target="src/b.py")
    store.record_event("edit", "applied 1 edit(s) (verify exit=0)", session_id=sid, target="src/a.py")
    store.record_event("decision", "Keep post-compact bundle ~21k tokens", session_id=sid, target="compact")
    # Small budget so resolved error for src/a.py must yield to unresolved src/b.py + decision + edit
    resume = store.build_resume_state(sid, max_bytes=360)
    assert "src/b.py" in resume
    assert "Keep post-compact bundle ~21k tokens" in resume
    # Unresolved src/b.py error and passing edit/decision win over resolved src/a.py error
    assert "src/a.py: applied 1 edit(s) (verify exit=1)" not in resume


def test_epoch_memory_ignores_url_encoded_file_uri_fragments() -> None:
    from frostbyte.epoch_memory import extract_memory_from_contents

    contents = [
        {
            "role": "model",
            "parts": [
                {
                    "text": (
                        "Updated [tool_policy.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tool_policy.py) "
                        "and src/frostbyte/condenser.py cleanly."
                    )
                }
            ],
        }
    ]
    mem = extract_memory_from_contents(contents)
    files = mem["files"]
    assert "tool_policy.py" in files
    assert "src/frostbyte/condenser.py" in files
    assert not any("20RTK" in f for f in files)


def test_prefix_rewriter_preserves_post_compact_continuity_bundle_verbatim(tmp_path: Path) -> None:
    """Regression: PrefixRewriter on n==2 post-compact turn must NEVER shred Continuity Bundle to 7k."""
    from frostbyte.mitm_summarizer import PrefixRewriter
    from frostbyte.tail_condenser import FrozenPrefixStore, prefix_hashes

    summary_body = (
        "# Resuming from a compaction\n"
        "This summary was generated at 2026-12-28T23:00:32+07:00.\n\n"
        "[FROSTBYTE_EPOCH_MEMORY rev=9 digest=abc123]\n"
        "DECISIONS:\n"
        + "\n".join(f"- Decision {i}: keep deterministic prefix stability and AST guards." for i in range(60))
        + "\n[/FROSTBYTE_EPOCH_MEMORY]\n\n"
        + f"{CONTINUITY_BUNDLE_MARKER} digest=feedbeef chars=40000]\n"
        + "\n".join(f"TURN_DETAIL_{i}: verified implementation details for module_{i}.py" for i in range(420))
        + f"\n{CONTINUITY_BUNDLE_END_MARKER}"
    )
    assert len(summary_body) > 30_000

    turn1 = [
        {"role": "user", "parts": [{"text": summary_body}]},
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\ndouble check Serena DNA\n</USER_REQUEST>"}]},
    ]

    store = FrozenPrefixStore(tmp_path / "frozen_prefixes.json")
    rw = PrefixRewriter(store, min_messages=20, min_chars=20_000, text_threshold=400)
    res = rw.apply(turn1)

    out_text = res["contents"][0]["parts"][0]["text"]
    assert out_text == summary_body
    assert "lines omitted]" not in out_text
    assert CONTINUITY_BUNDLE_MARKER in out_text
    assert "[FROSTBYTE_EPOCH_MEMORY" in out_text

    # Also verify self-healing if a stale poisoned frozen_prefixes entry exists from an older proxy build
    poison_hash = prefix_hashes(turn1[:1])[0]
    store.put(
        poison_hash,
        1,
        [{"role": "user", "parts": [{"text": "   - **Constraints:** truncated\n[+691 lines omitted]"}]}],
        raw_chars=len(summary_body),
        out_chars=393,
    )
    res_healed = rw.apply(turn1)
    assert res_healed["contents"][0]["parts"][0]["text"] == summary_body
    assert "lines omitted]" not in res_healed["contents"][0]["parts"][0]["text"]


def test_native_compact_injects_even_when_summary_prose_mentions_marker_names(tmp_path: Path) -> None:
    """Regression v1.6.3: prose mentioning `[FROSTBYTE_CONTINUITY_BUNDLE` must NOT block real injection."""
    import hashlib
    from frostbyte.mitm_pipeline import MitmPipeline
    from frostbyte.post_compact_continuity import has_injected_continuity_bundle

    pipe = MitmPipeline(mitm_dir=tmp_path)
    ws = str(tmp_path / "repo")
    Path(ws).mkdir(parents=True, exist_ok=True)
    ws_norm = ws.lower().replace("\\", "/").rstrip("/")
    from frostbyte.post_compact_continuity import post_compact_scope_key

    ws_key = post_compact_scope_key(ws, "sess-1")

    bundle_body = (
        f"{CONTINUITY_BUNDLE_MARKER} digest=abcdef1234567890 chars=120]\n"
        "## RECENT WORKING TAIL (PRE-COMPACT)\n"
        "TURN -1: verified post-compact bundle injection.\n"
        f"{CONTINUITY_BUNDLE_END_MARKER}"
    )
    pipe._continuity_snapshots[ws_key] = {
        "workspace_cwd": ws_norm,
        "bundle": bundle_body,
        "chars": len(bundle_body),
        "ts": 2000.0,
    }

    summary_with_prose_mention = (
        "<CONTEXT_SUMMARY>\n"
        "This summary was generated at 2026-12-28T23:21:43+07:00.\n"
        "- Added `_is_protected_summary_text()` to protect `[FROSTBYTE_CONTINUITY_BUNDLE`, "
        "`[FROSTBYTE_EPOCH_MEMORY`, and `<CONTEXT_SUMMARY>`.\n"
        "</CONTEXT_SUMMARY>"
    )
    contents = [{"role": "user", "parts": [{"text": summary_with_prose_mention}]}]
    origin_before = pipe._contents_origin_hash(contents)

    injected = pipe._apply_native_compact_epoch_memory(
        contents,
        fb_sid="sess-1",
        truth_key="default",
        request_cwd=ws,
        method="POST",
        host="example.com",
        path="/v1internal:streamGenerateContent",
    )
    assert injected is True
    out_text = contents[0]["parts"][0]["text"]
    assert has_injected_continuity_bundle(out_text) is True
    assert "TURN -1: verified post-compact bundle injection." in out_text

    # Origin hash must stay identical before and after injection (even with prose mention before the real header)
    origin_after = pipe._contents_origin_hash(contents)
    assert origin_after == origin_before

    # Second call on already-injected contents must be a no-op (no double injection)
    injected_again = pipe._apply_native_compact_epoch_memory(
        contents,
        fb_sid="sess-1",
        truth_key="default",
        request_cwd=ws,
        method="POST",
        host="example.com",
        path="/v1internal:streamGenerateContent",
    )
    assert injected_again is False
    assert contents[0]["parts"][0]["text"] == out_text


def test_resolve_continuity_bundle_uses_scoped_snapshot_not_legacy_sid(tmp_path: Path) -> None:
    """Only workspace/session-scoped snapshots are trusted."""
    import hashlib
    from frostbyte.mitm_pipeline import MitmPipeline

    pipe = MitmPipeline(mitm_dir=tmp_path)
    ws = str(tmp_path / "repo")
    Path(ws).mkdir(parents=True, exist_ok=True)
    ws_norm = ws.lower().replace("\\", "/").rstrip("/")
    from frostbyte.post_compact_continuity import post_compact_scope_key

    ws_key = post_compact_scope_key(ws, "sess-1")

    stale_bundle = (
        f"{CONTINUITY_BUNDLE_MARKER} digest=1111111111111111 chars=60]\n"
        "STALE_PRE_RESTART_BUNDLE\n"
        f"{CONTINUITY_BUNDLE_END_MARKER}"
    )
    fresh_bundle = (
        f"{CONTINUITY_BUNDLE_MARKER} digest=2222222222222222 chars=60]\n"
        "FRESH_POST_RESTART_BUNDLE\n"
        f"{CONTINUITY_BUNDLE_END_MARKER}"
    )
    pipe._continuity_snapshots["native_cp:sess-1"] = {
        "workspace_cwd": ws_norm,
        "bundle": stale_bundle,
        "chars": len(stale_bundle),
        "ts": 1000.0,
    }
    pipe._continuity_snapshots[ws_key] = {
        "workspace_cwd": ws_norm,
        "bundle": fresh_bundle,
        "chars": len(fresh_bundle),
        "ts": 2200.0,
    }

    bundle, key = pipe._resolve_continuity_bundle(
        fb_sid="sess-1",
        truth_key="default",
        request_cwd=ws,
    )
    assert key == ws_key
    assert "FRESH_POST_RESTART_BUNDLE" in bundle
    assert "STALE_PRE_RESTART_BUNDLE" not in bundle


def test_adversarial_marker_isolation_and_frozen_prefix(tmp_path):
    import time
    from frostbyte.epoch_memory import has_injected_epoch_memory
    from frostbyte.mitm_summarizer import PrefixRewriter
    from frostbyte.post_compact_continuity import build_continuity_bundle, has_injected_continuity_bundle

    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    repo_b = str(tmp_path / "repoB")
    repo_c = str(tmp_path / "repoC")
    bundle = build_continuity_bundle(tail_text="synthetic repo B detail")
    from frostbyte.post_compact_continuity import post_compact_scope_key

    scope = post_compact_scope_key(repo_b, "s")
    pipe._continuity_snapshots[scope] = dict(bundle=bundle, ts=time.time(), workspace_cwd=repo_b)
    assert pipe._resolve_continuity_bundle(fb_sid="s", truth_key="", request_cwd="") == ("", "")
    assert pipe._resolve_continuity_bundle(fb_sid="s", truth_key="", request_cwd=repo_c) == ("", "")
    pipe._continuity_snapshots[scope]["workspace_cwd"] = ""
    assert pipe._resolve_continuity_bundle(fb_sid="s", truth_key="", request_cwd=repo_b) == ("", "")
    pipe._continuity_snapshots[scope]["workspace_cwd"] = repo_b
    epoch = "[FROSTBYTE_EPOCH_MEMORY rev=1 digest=abcdef]\ncontext\n[/FROSTBYTE_EPOCH_MEMORY]"
    base = "<CONTEXT_SUMMARY>\nThis summary was generated at time T.\n```text\n" + bundle + "\n" + epoch + "\n```\n"
    a, b = base + "one\n</CONTEXT_SUMMARY>", base + "two\n</CONTEXT_SUMMARY>"
    msg = lambda text: {"role": "user", "parts": [{"text": text}]}
    assert not has_injected_continuity_bundle(a) and not has_injected_epoch_memory(a)
    assert pipe._contents_origin_hash([msg(a)]) != pipe._contents_origin_hash([msg(b)])
    assert pipe._contents_origin_hash([msg(a)]) == pipe._contents_origin_hash([msg(a + "\n\n" + epoch + "\n\n" + bundle)])
    kwargs = dict(fb_sid="s", truth_key="", method="POST", host="cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent")
    contents = [msg(a + "\n\n" + epoch)]
    assert pipe._apply_native_compact_epoch_memory(contents, request_cwd=repo_b, **kwargs)
    text = contents[0]["parts"][0]["text"]
    assert has_injected_continuity_bundle(text) and has_injected_epoch_memory(text)
    assert not pipe._apply_native_compact_epoch_memory(contents, request_cwd=repo_b, **kwargs)
    assert not pipe._apply_native_compact_epoch_memory([msg(a + "\n\n" + epoch)], request_cwd=repo_c, **kwargs)
    long = "<CONTEXT_SUMMARY>\n" + "a detailed fact\n" * 200 + "</CONTEXT_SUMMARY>"
    shorter = "<CONTEXT_SUMMARY>\n" + "a detailed fact\n" * 120 + "[+80 lines omitted]\n</CONTEXT_SUMMARY>"
    assert PrefixRewriter._is_poisoned_compact_entry({"messages": [msg(shorter)]}, [msg(long)])


def test_native_block_detection_handles_context_summary_mentions_and_nested_fences(tmp_path):
    from frostbyte.epoch_memory import has_injected_epoch_memory
    from frostbyte.post_compact_continuity import has_injected_continuity_bundle

    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    orig = "<CONTEXT_SUMMARY>\nSummary prose.\n</CONTEXT_SUMMARY>"
    epoch_with_tag = (
        "[FROSTBYTE_EPOCH_MEMORY rev=9 digest=6c08def86ac02184]\n"
        "DECISIONS:\n"
        "- Ensure `<CONTEXT_SUMMARY>` keeps file paths intact.\n"
        "[/FROSTBYTE_EPOCH_MEMORY]"
    )
    bundle_with_nested_fence = (
        "[FROSTBYTE_CONTINUITY_BUNDLE digest=c597c43a6f4165fc chars=400]\n"
        "ASSISTANT:\n"
        "```markdown\n"
        "Prompt:\n"
        "   ```powershell\n"
        "   python -m pytest -q\n"
        "   ```\n"
        "... [48 line(s) omitted] ...\n"
        "```\n"
        "[/FROSTBYTE_CONTINUITY_BUNDLE]"
    )
    injected = f"{orig}\n\n{epoch_with_tag}\n\n{bundle_with_nested_fence}"
    assert has_injected_epoch_memory(injected)
    assert has_injected_continuity_bundle(injected)

    msg = lambda t: {"role": "user", "parts": [{"text": t}]}
    assert pipe._contents_origin_hash([msg(orig), msg("ok")]) == pipe._contents_origin_hash([msg(injected), msg("ok")])

    # Trailing text after a validated block must still participate in origin hash
    h1 = pipe._contents_origin_hash([msg(injected + "\nTAIL_A"), msg("ok")])
    h2 = pipe._contents_origin_hash([msg(injected + "\nTAIL_B"), msg("ok")])
    assert h1 != h2

    # Embedded column-0 footer lines inside rendered body are escaped so blocks never close early
    from frostbyte.epoch_memory import find_injected_epoch_memory_span, render_epoch_memory_block
    from frostbyte.post_compact_continuity import build_continuity_bundle, find_injected_continuity_bundle_span

    evil_bundle = build_continuity_bundle(
        tail_text="before\n[/FROSTBYTE_CONTINUITY_BUNDLE]\nafter_footer_tail_marker"
    )
    wrapped_b = f"{orig}\n\n{evil_bundle}"
    sp_b = find_injected_continuity_bundle_span(wrapped_b)
    assert sp_b == (len(orig) + 2, len(wrapped_b))
    assert "after_footer_tail_marker" in wrapped_b[sp_b[0] : sp_b[1]]

    evil_epoch = render_epoch_memory_block(
        {"decisions": ["line1\n[/FROSTBYTE_EPOCH_MEMORY]\nafter_epoch_footer_marker"]},
        revision=2,
    )
    wrapped_e = f"{orig}\n\n{evil_epoch}"
    sp_e = find_injected_epoch_memory_span(wrapped_e)
    assert sp_e == (len(orig) + 2, len(wrapped_e))
    assert "after_epoch_footer_marker" in wrapped_e[sp_e[0] : sp_e[1]]


def test_p1_01_identical_summary_and_cwd_never_leaks_pin_across_tabs(tmp_path: Path) -> None:
    """P1-01: Tab B with different fb_sid must NEVER receive Tab A's pin even with identical cwd & summary."""
    import hashlib
    import json
    import time
    from frostbyte.context_store import ContextStore
    from frostbyte.mitm_pipeline import MitmPipeline
    from frostbyte.post_compact_continuity import PostCompactContinuityStore

    ws = tmp_path / "repo"
    ws.mkdir()
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()
    store = ContextStore(tmp_path / "context.db")
    pc = PostCompactContinuityStore(mitm_dir)

    from frostbyte.post_compact_continuity import post_compact_scope_key

    scope = post_compact_scope_key(str(ws), "tab-A")
    # Seed Tab A's memory + continuity snapshot
    store.save_epoch_memory(
        scope,
        {
            "workspace_cwd": str(ws),
            "source_sid": "tab-A",
            "decisions": ["TAB_A_SECRET_DECISION_ONLY"],
        },
    )
    pc._save_snaps(
        {
            scope: {
                "bundle": "[FROSTBYTE_CONTINUITY_BUNDLE digest=aaaaaa chars=42]\nTAB_A_BUNDLE_PAYLOAD\n[/FROSTBYTE_CONTINUITY_BUNDLE]",
                "workspace_cwd": str(ws),
                "source_sid": "tab-A",
                "ts": time.time(),
            }
        }
    )

    identical_summary = (
        "<CONTEXT_SUMMARY>\n"
        "This summary was generated at 2026-12-29T01:00:00+07:00.\n"
        "# Previous Session Summary\n"
        "Generic identical summary text.\n"
        "</CONTEXT_SUMMARY>"
    )

    # Tab A injects and creates its v3 pin
    tab_a_contents = [{"role": "user", "parts": [{"text": identical_summary}]}]
    applied_a, _, _ = pc.apply_post_compact_injection(
        tab_a_contents,
        store=store,
        fb_sid="tab-A",
        truth_key="tk-A",
        request_cwd=str(ws),
    )
    assert applied_a is True
    assert "TAB_A_SECRET_DECISION_ONLY" in tab_a_contents[0]["parts"][0]["text"]

    # Also plant a legacy unscoped v2 pin matching identical_summary on disk -> must NOT be used as cross-tab fallback
    v2_seed = json.dumps(["workspace-pin-v2", str(ws).lower().replace("\\", "/"), identical_summary], ensure_ascii=False)
    v2_id = "v2:" + hashlib.sha256(v2_seed.encode("utf-8")).hexdigest()[:24]
    pc._save_pins({v2_id: "LEGACY_UNSCOPED_V2_LEAK"})

    # Tab B with DIFFERENT fb_sid but IDENTICAL cwd + IDENTICAL summary must receive NOTHING from Tab A or legacy v2
    tab_b_contents = [{"role": "user", "parts": [{"text": identical_summary}]}]
    applied_b, _, _ = pc.apply_post_compact_injection(
        tab_b_contents,
        store=store,
        fb_sid="tab-B",
        truth_key="tk-B",
        request_cwd=str(ws),
    )
    assert applied_b is False
    assert "TAB_A_SECRET_DECISION_ONLY" not in tab_b_contents[0]["parts"][0]["text"]
    assert "LEGACY_UNSCOPED_V2_LEAK" not in tab_b_contents[0]["parts"][0]["text"]

    # Verify MitmPipeline Gemini path has the exact same session-bound pin isolation
    pipe = MitmPipeline(mitm_dir)
    pipe_a = [{"role": "user", "parts": [{"text": identical_summary}]}]
    assert pipe._apply_native_compact_epoch_memory(
        pipe_a,
        fb_sid="tab-A",
        truth_key="tk-A",
        request_cwd=str(ws),
        method="POST",
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
    ) is True
    pipe_b = [{"role": "user", "parts": [{"text": identical_summary}]}]
    assert pipe._apply_native_compact_epoch_memory(
        pipe_b,
        fb_sid="tab-B",
        truth_key="tk-B",
        request_cwd=str(ws),
        method="POST",
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
    ) is False
    assert "TAB_A_SECRET_DECISION_ONLY" not in pipe_b[0]["parts"][0]["text"]


def test_p1_02_concurrent_pin_and_snapshot_writers_never_lose_updates(tmp_path: Path) -> None:
    """P1-02: Two concurrent writers saving distinct pins/snapshots must preserve BOTH entries (no lost update)."""
    import json
    import threading
    import time
    from frostbyte.post_compact_continuity import PostCompactContinuityStore

    s1 = PostCompactContinuityStore(tmp_path)
    s2 = PostCompactContinuityStore(tmp_path)
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def _writer(store_obj: PostCompactContinuityStore, idx: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for n in range(10):
                store_obj._save_pins({f"v3:writer{idx}_{n:02d}": f"pin_payload_{idx}_{n}"})
                store_obj._save_snaps(
                    {
                        f"native_cp:w{idx}_{n:02d}": {
                            "bundle": f"bundle_{idx}_{n}",
                            "workspace_cwd": str(tmp_path),
                            "source_sid": f"sid-{idx}",
                            "ts": time.time(),
                        }
                    }
                )
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_writer, args=(s1, 1))
    t2 = threading.Thread(target=_writer, args=(s2, 2))
    t1.start()
    t2.start()
    t1.join(timeout=15.0)
    t2.join(timeout=15.0)
    assert not errors

    pins_disk = json.loads((tmp_path / "native_cp_pins.json").read_text(encoding="utf-8"))
    for idx in (1, 2):
        for n in range(10):
            assert pins_disk.get(f"v3:writer{idx}_{n:02d}") == f"pin_payload_{idx}_{n}"
    snaps_disk = json.loads((tmp_path / "continuity_snapshots.json").read_text(encoding="utf-8"))
    assert len(snaps_disk) == 16  # capped cleanly at 16 without corruption or lost writes


def test_p2_01_capture_working_set_snapshot_includes_staged_only_diffs(tmp_path: Path) -> None:
    """P2-01: Staged-only git changes must appear in GIT STAGED DIFF STAT and ACTIVE STAGED DIFFS."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    mod = repo / "feature.py"
    mod.write_text("enabled = False\n", encoding="utf-8")
    subprocess.run(["git", "add", "feature.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

    # Modify and stage (no unstaged diff remaining)
    mod.write_text("enabled = True\nstaged_feature = 'READY'\n", encoding="utf-8")
    subprocess.run(["git", "add", "feature.py"], cwd=repo, check=True, capture_output=True)

    snap = capture_working_set_snapshot(str(repo), touched_files=["feature.py"], max_chars=6000)
    assert "GIT STATUS:" in snap
    assert "GIT HEAD (LIVE AT COMPACT):" in snap
    assert "GIT STAGED DIFF STAT:" in snap
    assert "ACTIVE STAGED DIFFS (READY TO COMMIT):" in snap
    assert "+staged_feature = 'READY'" in snap


def test_post_compact_rejects_anonymous_and_content_derived_identity(tmp_path):
    from frostbyte.post_compact_continuity import PostCompactContinuityStore, build_post_compact_pin_id

    pc = PostCompactContinuityStore(tmp_path)
    summary = "# Resuming from a compaction\nIdentical summary in two tabs"
    cwd = str(tmp_path)
    for weak_key in ("", "default", "anon", "msg0:same", "byom:provider:model:msg0:same"):
        assert not build_post_compact_pin_id(cwd_norm=cwd, orig_text=summary, truth_key=weak_key)
        contents = [{"role": "user", "parts": [{"text": summary}]}]
        # No ContextStore: a rejected request must not reach snapshot lookup.
        assert pc.apply_post_compact_injection(
            contents, store=None, fb_sid="", truth_key=weak_key, request_cwd=cwd,
        ) == (False, 0, 0)
        assert contents[0]["parts"][0]["text"] == summary
    assert build_post_compact_pin_id(cwd_norm=cwd, orig_text=summary, fb_sid="tab-a").startswith("v4:")

