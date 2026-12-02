"""Tests for tools/analyze_cache.py per-session cache-miss attribution."""

from __future__ import annotations

import unittest

import tests._path  # noqa: F401
from tools.analyze_cache import analyze


class TestAnalyzeCache(unittest.TestCase):
    def test_interleaved_sessions_do_not_trigger_false_thinking_level_changed(self) -> None:
        usage = [
            # Session A turn 1 (MEDIUM)
            {
                "ts": "2026-12-02T10:00:00Z",
                "status_code": 200,
                "model": "gemini-4-hydrogen",
                "messages": 10,
                "prompt_tokens": 30000,
                "cached_tokens": 0,
                "thinking_level_req": "MEDIUM",
                "sys_hash": "s1",
                "tools_hash": "t1",
            },
            # Session B turn 1 (HIGH)
            {
                "ts": "2026-12-02T10:00:05Z",
                "status_code": 200,
                "model": "gemini-4-hydrogen",
                "messages": 2,
                "prompt_tokens": 15000,
                "cached_tokens": 0,
                "thinking_level_req": "HIGH",
                "sys_hash": "s1",
                "tools_hash": "t1",
            },
            # Session A turn 2 (MEDIUM, warm cache hit from Session A turn 1)
            {
                "ts": "2026-12-02T10:00:10Z",
                "status_code": 200,
                "model": "gemini-4-hydrogen",
                "messages": 12,
                "prompt_tokens": 32000,
                "cached_tokens": 29990,
                "thinking_level_req": "MEDIUM",
                "sys_hash": "s1",
                "tools_hash": "t1",
            },
            # Session B turn 2 (HIGH, warm cache hit from Session B turn 1)
            {
                "ts": "2026-12-02T10:00:15Z",
                "status_code": 200,
                "model": "gemini-4-hydrogen",
                "messages": 4,
                "prompt_tokens": 17000,
                "cached_tokens": 14990,
                "thinking_level_req": "HIGH",
                "sys_hash": "s1",
                "tools_hash": "t1",
            },
        ]
        res = analyze(usage, [], ttl=300)
        self.assertEqual(res["tot"]["sessions"], 2)
        self.assertEqual(res["causes"]["thinking_level_changed"], 0)
        self.assertEqual(res["causes"]["first_turn_of_session"], 2)
        self.assertEqual(res["causes"]["ok"], 2)
        self.assertLess(res["tot"]["excess"], 100)

    def test_explicit_session_key_detects_real_mid_session_thinking_change(self) -> None:
        usage = [
            {
                "ts": "2026-12-02T10:00:00Z",
                "status_code": 200,
                "model": "gemini-4-hydrogen",
                "session_key": "abc123",
                "messages": 2,
                "prompt_tokens": 20000,
                "cached_tokens": 0,
                "thinking_level_req": "HIGH",
            },
            {
                "ts": "2026-12-02T10:00:10Z",
                "status_code": 200,
                "model": "gemini-4-hydrogen",
                "session_key": "abc123",
                "messages": 4,
                "prompt_tokens": 22000,
                "cached_tokens": 0,
                "thinking_level_req": "LOW",
            },
        ]
        res = analyze(usage, [], ttl=300)
        self.assertEqual(res["tot"]["sessions"], 1)
        self.assertEqual(res["causes"]["thinking_level_changed"], 1)
        self.assertEqual(res["cause_tok"]["thinking_level_changed"], 20000)


if __name__ == "__main__":
    unittest.main()
