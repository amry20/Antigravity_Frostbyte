"""Tests for the MITM prefix summarizer: determinism, protocol safety, cache stability."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

import tests._path  # noqa: F401
from frostbyte.mitm_summarizer import (
    FrozenPrefixStore,
    PrefixRewriter,
    prefix_hashes,
    select_key_lines,
    summarize_segment,
)


def fixed_history(n_turns: int = 25) -> list[dict]:
    msgs: list[dict] = [{"role": "user", "parts": [{"text": "Fix the failing test"}]}]
    for i in range(n_turns):
        noise = "\n".join(f"noise line {j} " + "a" * 30 for j in range(120))
        msgs.append({"role": "model", "parts": [
            {"text": f"Step {i}: running the build now to check for regressions. " * 6},
            {"functionCall": {"name": "run_command", "args": {"CommandLine": f"make step{i}", "thoughtSignature": "sig_secret"}}},
        ]})
        msgs.append({"role": "user", "parts": [
            {"functionResponse": {"name": "run_command", "response": {"output": noise}}},
        ]})
        msgs.append({"role": "model", "parts": [{"text": f"Step {i} done. " * 3}]})
    return msgs


class TestSummarizeSegment(unittest.TestCase):
    def setUp(self) -> None:
        self.orig = fixed_history()
        self.rewritten, self.raw, self.out = summarize_segment(self.orig)

    def test_deterministic(self) -> None:
        again, _, _ = summarize_segment(self.orig)
        self.assertEqual(json.dumps(self.rewritten), json.dumps(again))

    def test_head_shrinks(self) -> None:
        self.assertLess(self.out, self.raw * 0.5)

    def test_function_call_verbatim(self) -> None:
        orig_calls = [p for m in self.orig for p in m.get("parts", []) if p.get("functionCall") is not None]
        new_calls = [p for m in self.rewritten for p in m.get("parts", []) if p.get("functionCall") is not None]
        self.assertEqual(len(orig_calls), len(new_calls))
        for o, n in zip(orig_calls, new_calls):
            self.assertEqual(o, n)
        self.assertIn("sig_secret", json.dumps(new_calls[0]))

    def test_function_response_pairing_and_name(self) -> None:
        orig_names = [p["functionResponse"]["name"] for m in self.orig for p in m.get("parts", []) if p.get("functionResponse")]
        new_names = [p["functionResponse"]["name"] for m in self.rewritten for p in m.get("parts", []) if p.get("functionResponse")]
        self.assertEqual(orig_names, new_names)
        fr = [p for m in self.rewritten for p in m.get("parts", []) if p.get("functionResponse")][0]
        self.assertTrue(fr["functionResponse"]["response"].get("frostbyte_mitm_summary"))
        self.assertLess(len(fr["functionResponse"]["response"]["output"]), 500)

    def test_short_text_untouched(self) -> None:
        short = [{"role": "user", "parts": [{"text": "keep me"}]}]
        out, raw, outc = summarize_segment(short)
        self.assertEqual(out, short)
        self.assertEqual(raw, outc)


class TestPrefixStability(unittest.TestCase):
    def _rewriter(self, tmp: str, **kw) -> PrefixRewriter:
        return PrefixRewriter(FrozenPrefixStore(Path(tmp) / "frozen.json"), **kw)

    def test_prefix_hash_stable_when_appended(self) -> None:
        hist = fixed_history(5)
        h1 = prefix_hashes(hist[:-2])
        h2 = prefix_hashes(hist[:-2] + [{"role": "user", "parts": [{"text": "new turn"}]}])
        self.assertEqual(h1, h2[: len(h1)])

    def test_rewrite_frozen_across_growing_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._rewriter(tmp, tail_keep=4, min_messages=6, extend_min=999)
            hist = fixed_history(10)
            r1 = rw.apply(hist)
            # Append a few new turns: prefix served must be byte-identical.
            for extra in range(3):
                hist = hist + fixed_history(1)[1:]
                rN = rw.apply(hist)
                self.assertEqual(
                    json.dumps(r1["contents"][: r1["boundary"]]),
                    json.dumps(rN["contents"][: r1["boundary"]]),
                )
                self.assertFalse(rN["fresh"] and rN["extended"])
            # Tail beyond boundary is raw history.
            self.assertEqual(rN["contents"][rN["boundary"]:], hist[rN["boundary"]:])
            self.assertLess(rN["boundary"], len(hist))

    def test_boundary_extends_only_after_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._rewriter(tmp, tail_keep=2, min_messages=6, extend_min=10, extend_min_chars=0)
            hist = fixed_history(8)
            b1 = rw.apply(hist)["boundary"]
            # +2 turns: below extend_min -> boundary must not move.
            hist += fixed_history(2)[1:]
            r2 = rw.apply(hist)
            self.assertEqual(r2["boundary"], b1)
            # +8 more turns: boundary must advance.
            hist += fixed_history(8)[1:]
            r3 = rw.apply(hist)
            self.assertGreater(r3["boundary"], b1)

    def test_boundary_holds_below_extend_min_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._rewriter(tmp, tail_keep=2, min_messages=6, extend_min=4, extend_min_chars=24_000)
            hist = fixed_history(8)
            r1 = rw.apply(hist)
            b1 = r1["boundary"]
            # Append 6 small messages (>= extend_min=4, but total delta < 24k chars)
            small_extra = [{"role": "user", "parts": [{"text": "ok"}]} for _ in range(6)]
            r2 = rw.apply(hist + small_extra)
            self.assertEqual(r2["boundary"], b1)
            self.assertFalse(r2["extended"])
            self.assertFalse(r2["fresh"])

    def test_store_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._rewriter(tmp, tail_keep=4, min_messages=6)
            hist = fixed_history(8)
            r1 = rw.apply(hist)
            rw2 = PrefixRewriter(FrozenPrefixStore(Path(tmp) / "frozen.json"), tail_keep=4, min_messages=6)
            r2 = rw2.apply(hist)
            self.assertEqual(json.dumps(r1["contents"]), json.dumps(r2["contents"]))

    def test_small_history_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._rewriter(tmp)
            small = fixed_history(3)
            r = rw.apply(small)
            self.assertTrue(r.get("skipped"))
            self.assertEqual(r["contents"], small)

    def test_size_triggered_below_min_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 16 messages (< DEFAULT_MIN_MESSAGES=20), but > 24k chars
            rw = self._rewriter(tmp, min_messages=20, min_chars=20_000)
            hist = fixed_history(5)
            r = rw.apply(hist)
            self.assertFalse(r.get("skipped"))
            self.assertTrue(r["fresh"])
            self.assertLess(r["out_chars"], r["raw_chars"])

    def test_single_message_large_parts_condensed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._rewriter(tmp, min_messages=20, min_chars=2_000)
            noise = "\n".join(f"log line {i} " + "x" * 40 for i in range(100))
            single = [{
                "role": "user",
                "parts": [
                    {"text": "A" * 1500},
                    {"functionCall": {"name": "run_command", "args": {"CommandLine": "ls"}, "thoughtSignature": "keep_sig"}},
                    {"functionResponse": {"name": "run_command", "response": {"output": noise}}},
                    {"text": "recent tail message 1"},
                    {"text": "recent tail message 2"},
                ],
            }]
            r = rw.apply(single)
            self.assertFalse(r.get("skipped"))
            self.assertTrue(r["fresh"])
            self.assertLess(r["out_chars"], r["raw_chars"])
            parts = r["contents"][0]["parts"]
            # thoughtSignature and tail parts must remain intact
            self.assertEqual(parts[1]["functionCall"]["thoughtSignature"], "keep_sig")
            self.assertEqual(parts[-1]["text"], "recent tail message 2")
            self.assertEqual(parts[-2]["text"], "recent tail message 1")
            self.assertTrue(parts[2]["functionResponse"]["response"].get("frostbyte_mitm_summary"))

    def test_single_message_parts_frozen_across_growth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rewriter = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "p.json"),
                min_messages=3,
                min_chars=1000,
                extend_min=4,
            )
            base_parts = [
                {"text": "A" * 1500},
                {"functionCall": {"name": "run_command", "args": {"cmd": "ls"}, "thoughtSignature": "sig1"}},
                {"functionResponse": {"name": "run_command", "response": {"output": "\n".join(f"line {i}" for i in range(60))}}},
                {"text": "tail 1"},
                {"text": "tail 2"},
            ]
            r1 = rewriter.apply([{"role": "user", "parts": list(base_parts)}])
            self.assertTrue(r1["fresh"])
            frozen_prefix_1 = r1["contents"][0]["parts"][: r1["boundary"]]

            # Append 2 new parts -> must hit frozen prefix (byte-identical!) without rewriting
            r2 = rewriter.apply([{"role": "user", "parts": list(base_parts) + [{"text": "tail 3"}, {"text": "tail 4"}]}])
            self.assertFalse(r2["fresh"])
            self.assertFalse(r2["extended"])
            self.assertGreater(r2["prefix_saved_chars"], 0)
            self.assertEqual(r2["contents"][0]["parts"][: len(frozen_prefix_1)], frozen_prefix_1)

    def test_read_tool_preserves_higher_budget(self) -> None:
        content = "\n".join(f"{i}: def fn_{i}(): pass" for i in range(25))  # ~540 chars (>400, <=900)
        seg = [
            {
                "role": "user",
                "parts": [
                    {"functionResponse": {"name": "read_file", "response": {"output": content}}},
                ],
            }
        ]
        out, _, _ = summarize_segment(seg)
        # ~550 chars <= DEFAULT_READ_RESPONSE_BUDGET (900), so read_file output stays intact
        self.assertEqual(out[0]["parts"][0]["functionResponse"]["response"]["output"], content)

    def test_frozen_hit_reports_prefix_saved_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rewriter = PrefixRewriter(FrozenPrefixStore(Path(tmp) / "p.json"))
            h1 = fixed_history(12)
            r1 = rewriter.apply(h1)
            self.assertTrue(r1["fresh"])
            r2 = rewriter.apply(h1 + [{"role": "user", "parts": [{"text": "extra 1"}]}, {"role": "model", "parts": [{"text": "extra 2"}]}])
            self.assertFalse(r2["fresh"])
            self.assertFalse(r2["extended"])
            self.assertGreater(r2["prefix_saved_chars"], 0)


class TestSelectKeyLines(unittest.TestCase):
    def test_template_dedup_and_error_signal_preservation(self) -> None:
        lines = [
            "2026-12-01T00:10:00Z INFO Worker 1 processed item 101 in 12ms",
            "2026-12-01T00:10:01Z INFO Worker 2 processed item 102 in 14ms",
            "unrelated config loaded from pyproject.toml",
            "2026-12-01T00:10:02Z INFO Worker 3 processed item 103 in 11ms",
            "Traceback (most recent call last):",
            "AssertionError: expected status 200 got 500 in src/frostbyte/hook.py:42",
            "1 failed, 39 passed in 2.45s",
        ]
        # Repeat non-adjacent worker spam to inflate input
        text = "\n".join(lines[:4] * 15 + lines[4:])
        out = select_key_lines(text, budget=450)
        self.assertLessEqual(len(out), 450)
        self.assertIn("[×", out)
        self.assertIn("AssertionError", out)
        self.assertIn("1 failed, 39 passed", out)

    def test_determinism_and_latency_2000_lines(self) -> None:
        text = "\n".join(
            [f"2026-12-01T00:00:{i % 60:02d}Z step {i} processed id {i * 17}" for i in range(1995)]
            + [
                "ERROR: connection refused on port 8082",
                "FAIL tests/test_hook.py::test_rewrite",
                "summary: 1 failed, 40 passed",
            ]
        )
        t0 = time.perf_counter()
        out1 = select_key_lines(text, budget=500)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        out2 = select_key_lines(text, budget=500)
        self.assertEqual(out1, out2)
        self.assertLessEqual(len(out1), 500)
        self.assertLess(dt_ms, 50.0)
        self.assertIn("ERROR: connection refused", out1)

    def test_function_response_dict_unwraps_output_for_select_key_lines(self) -> None:
        log_lines = [
            f"2026-12-01T00:00:{i % 60:02d}Z INFO Worker {i} processed item {i * 3}"
            for i in range(40)
        ] + [
            "AssertionError: expected 200 got 500 in src/frostbyte/hook.py:42",
            "1 failed, 39 passed in 1.2s",
        ]
        seg = [
            {
                "role": "user",
                "parts": [
                    {"functionResponse": {"name": "run_command", "response": {"output": "\n".join(log_lines)}}},
                ],
            }
        ]
        out, _, _ = summarize_segment(seg, response_budget=400)
        summary_out = out[0]["parts"][0]["functionResponse"]["response"]["output"]
        self.assertFalse(summary_out.startswith("JSON object (1 keys):"))
        self.assertIn("AssertionError", summary_out)
        self.assertIn("[×", summary_out)

        # Multi-key dict with scalar metadata + large output
        seg_multi = [
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": "run_command",
                            "response": {"exit_code": 1, "output": "\n".join(log_lines)},
                        }
                    },
                ],
            }
        ]
        out_multi, _, _ = summarize_segment(seg_multi, response_budget=400)
        summary_multi = out_multi[0]["parts"][0]["functionResponse"]["response"]["output"]
        self.assertIn("exit_code=1", summary_multi)
        self.assertIn("AssertionError", summary_multi)

    def test_boundary_force_extends_on_large_char_delta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "p.json"),
                tail_keep=2,
                min_messages=6,
                extend_min=48,
                extend_min_chars=1_000,
                extend_force_chars=5_000,
            )
            hist = fixed_history(6)
            r1 = rw.apply(hist)
            b1 = r1["boundary"]
            # Append 2 turns (6 msgs < extend_min=48) but > extend_force_chars=5000
            r2 = rw.apply(hist + fixed_history(2)[1:])
            self.assertTrue(r2["extended"])
            self.assertGreater(r2["boundary"], b1)

    def test_lru_eviction_preserves_hot_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = FrozenPrefixStore(Path(tmp) / "p.json", max_entries=2)
            rw = PrefixRewriter(store, tail_keep=2, min_messages=4)
            h_hot = fixed_history(4)
            h_cold = fixed_history(5)
            h_new = fixed_history(6)
            rw.apply(h_hot)
            rw.apply(h_cold)
            # Touch h_hot so h_cold becomes LRU
            rw.apply(h_hot)
            # Insert h_new -> should evict h_cold, keeping h_hot
            rw.apply(h_new)
            hot_hash = prefix_hashes(h_hot)[len(h_hot) - 2 - 1]
            cold_hash = prefix_hashes(h_cold)[len(h_cold) - 2 - 1]
            self.assertIsNotNone(store.get(hot_hash))
            self.assertIsNone(store.get(cold_hash))

    def test_single_part_oneshot_does_not_pollute_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = FrozenPrefixStore(Path(tmp) / "p.json", max_entries=4)
            rw = PrefixRewriter(store, min_messages=20, min_chars=1_000)
            oneshot = [
                {
                    "role": "user",
                    "parts": [{"text": "\n".join(f"line {i} " + "x" * 30 for i in range(60))}],
                }
            ]
            r = rw.apply(oneshot)
            self.assertTrue(r["fresh"])
            self.assertLess(r["out_chars"], r["raw_chars"])
            self.assertEqual(len(store.entries()), 0)


if __name__ == "__main__":
    unittest.main()
