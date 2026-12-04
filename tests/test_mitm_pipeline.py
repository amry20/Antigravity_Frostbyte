"""Unit tests for MitmPipeline without mitmproxy."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from frostbyte.mitm_pipeline import MitmPipeline


def test_mitm_pipeline_ignores_unrelated_host(tmp_path: Path) -> None:
    pipe = MitmPipeline(mitm_dir=tmp_path)
    out = asyncio.run(
        pipe.process_request(
            host="example.com",
            path="/v1/generateContent",
            headers={"content-type": "application/json"},
            raw_text='{"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}',
        )
    )
    assert out.rewritten_text is None
    assert out.metadata == {}


def test_mitm_pipeline_quota_capture_and_usage_tracking(tmp_path: Path) -> None:
    pipe = MitmPipeline(mitm_dir=tmp_path)

    quota_req = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:retrieveUserQuotaSummary",
            headers={"content-type": "application/json"},
            raw_text="{}",
        )
    )
    assert quota_req.metadata.get("frostbyte_quota_endpoint") == "/v1internal:retrieveUserQuotaSummary"

    quota_resp = pipe.process_response(
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:retrieveUserQuotaSummary",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_text=json.dumps({"models": [{"model": "gemini-2.5-pro", "remainingFraction": 0.75}]}),
        metadata=quota_req.metadata,
    )
    assert quota_resp.rewritten_text is None
    assert (tmp_path / "quota_state.json").is_file()


def test_mitm_pipeline_processes_generate_content_and_records_usage(tmp_path: Path) -> None:
    pipe = MitmPipeline(mitm_dir=tmp_path)
    payload = {
        "model": "gemini-2.5-pro",
        "contents": [
            {"role": "user", "parts": [{"text": "hello"}]},
            {"role": "model", "parts": [{"text": "world"}]},
        ],
    }
    req_out = asyncio.run(
        pipe.process_request(
            host="generativelanguage.googleapis.com",
            path="/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"Content-Type": "application/json"},
            raw_text=json.dumps(payload),
        )
    )
    assert "frostbyte_req" in req_out.metadata

    resp_bytes = json.dumps(
        {
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 30,
                "cachedContentTokenCount": 80,
                "totalTokenCount": 150,
            }
        }
    ).encode("utf-8")
    resp_out = pipe.process_response(
        host="generativelanguage.googleapis.com",
        path="/v1beta/models/gemini-2.5-pro:generateContent",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=resp_bytes,
        metadata=req_out.metadata,
    )
    assert resp_out.usage_entry is not None
    assert resp_out.usage_entry["prompt_tokens"] == 120
    assert resp_out.usage_entry["cached_tokens"] == 80
    assert (tmp_path / "usage.jsonl").is_file()


def test_mitm_pipeline_processes_json_when_content_type_missing(tmp_path: Path) -> None:
    pipe = MitmPipeline(mitm_dir=tmp_path)
    payload = {
        "contents": [
            {"role": "user", "parts": [{"text": "hello"}]},
            {"role": "model", "parts": [{"text": "hi"}]},
        ]
    }
    req_out = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent",
            headers={},
            raw_text=json.dumps(payload),
        )
    )
    assert "frostbyte_req" in req_out.metadata
    assert req_out.metadata["frostbyte_req"]["messages"] == 2
