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


def test_shaping_config_post_compact_knobs(tmp_path: Path) -> None:
    defaults = default_shaping_config()
    assert defaults["post_compact_continuity_enabled"] is True
    assert defaults["post_compact_bundle_max_chars"] == 56_000
    assert defaults["post_compact_tail_turns"] == 5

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
