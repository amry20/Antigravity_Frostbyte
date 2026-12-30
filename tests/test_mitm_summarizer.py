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
    build_compaction_pair,
    build_llm_compaction_pair,
    build_llm_compaction_prompt,
    condense_helper_contents,
    consolidate_prior_epoch_state,
    is_fresh_user_text_turn,
    measure_contents_breakdown,
    measure_reread_rate,
    prefix_hashes,
    sanitize_llm_compaction_summary,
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
            rw = self._rewriter(tmp, tail_keep=4, min_messages=6, extend_min=999, tail_eager_min_chars=2_000)
            hist = fixed_history(10)
            r1 = rw.apply(hist)
            previous_contents = r1["contents"]
            # Append a few new turns: prefix served must be byte-identical.
            for extra in range(3):
                hist = hist + fixed_history(1)[1:]
                rN = rw.apply(hist)
                self.assertEqual(
                    json.dumps(r1["contents"][: r1["boundary"]]),
                    json.dumps(rN["contents"][: r1["boundary"]]),
                )
                self.assertEqual(previous_contents, rN["contents"][: len(previous_contents)])
                previous_contents = rN["contents"]
                self.assertFalse(rN["fresh"] and rN["extended"])
            # Active command results shrink, while the frozen prefix stays identical.
            tail_responses = [
                p["functionResponse"]["response"]
                for m in rN["contents"][rN["boundary"]:]
                for p in m.get("parts", [])
                if "functionResponse" in p
            ]
            self.assertTrue(tail_responses)
            self.assertTrue(all(r.get("frostbyte_mitm_summary") for r in tail_responses))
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
            small = [
                {"role": "user", "parts": [{"text": "question"}]},
                {"role": "model", "parts": [{"text": "answer"}]},
                {"role": "user", "parts": [{"text": "thanks"}]},
            ]
            r = rw.apply(small)
            self.assertTrue(r.get("skipped"))
            self.assertEqual(r["contents"], small)

    def test_latest_command_response_is_read_before_tail_condensation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._rewriter(tmp, min_messages=3, tail_keep=2, tail_eager_min_chars=2_000)
            noise = "\n".join(f"build line {i}: " + "x" * 40 for i in range(100)) + "\nAssertionError: expected 2 got 3"
            call = {"functionCall": {"name": "run_command", "args": {"CommandLine": "pytest"}, "thoughtSignature": "sig"}}
            history = [
                {"role": "user", "parts": [{"text": "Run tests"}]},
                {"role": "model", "parts": [call]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"exit_code": 1, "output": noise}}}]},
            ]
            first = rw.apply(history)
            self.assertFalse(first.get("tail_rewritten"))
            self.assertEqual(first["contents"][1]["parts"][0], call)
            self.assertEqual(first["contents"][2], history[2])
            second = rw.apply(history + [{"role": "model", "parts": [{"text": "Next step"}]}])
            self.assertTrue(second["tail_rewritten"])
            self.assertGreater(second["tail_raw_chars"], second["tail_out_chars"])
            self.assertEqual(first["contents"][: first["boundary"]], second["contents"][: first["boundary"]])
            self.assertNotEqual(first["contents"][2], second["contents"][2])
            response = second["contents"][2]["parts"][0]["functionResponse"]
            self.assertEqual(response["name"], "run_command")
            self.assertTrue(response["response"]["frostbyte_mitm_summary"])
            self.assertIn("exit_code=1", response["response"]["output"])
            self.assertIn("AssertionError", response["response"]["output"])
            third = rw.apply(history + [
                {"role": "model", "parts": [{"text": "Next step"}]},
                {"role": "user", "parts": [{"text": "Continue"}]},
            ])
            self.assertEqual(second["contents"], third["contents"][:4])

    def test_active_read_response_is_not_condensed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._rewriter(tmp)
            response = {"functionResponse": {"name": "read_file", "response": {"output": "code\n" * 1000}}}
            history = [
                {"role": "user", "parts": [{"text": "Inspect file"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"path": "a.py"}}}]},
                {"role": "user", "parts": [response]},
            ]
            result = rw.apply(history)
            self.assertTrue(result.get("skipped"))
            self.assertEqual(result["contents"][2]["parts"][0], response)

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
            self.assertEqual(parts[2]["functionResponse"]["response"], {"output": noise})

    def test_two_message_latest_response_stays_raw_until_next_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._rewriter(tmp, min_messages=20, min_chars=2_000, tail_eager_min_chars=2_000)
            noise = "\n".join(f"result line {i} " + "x" * 30 for i in range(100))
            history = [
                {"role": "user", "parts": [{"text": "A" * 2_500}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": noise}}}]},
            ]
            first = rw.apply(history)
            self.assertEqual(first["contents"][1], history[1])
            second = rw.apply(history + [{"role": "model", "parts": [{"text": "Continue"}]}])
            self.assertEqual(first["contents"][0], second["contents"][0])
            self.assertTrue(second["contents"][1]["parts"][0]["functionResponse"]["response"]["frostbyte_mitm_summary"])

    def test_existing_parts_cache_cannot_hide_latest_response(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "frozen.json"
            noise = "\n".join(f"log line {i} " + "x" * 40 for i in range(100))
            message = {"role": "user", "parts": [
                {"text": "A" * 1_500},
                {"functionResponse": {"name": "run_command", "response": {"output": noise}}},
                {"text": "tail one"},
                {"text": "tail two"},
            ]}
            legacy = PrefixRewriter(FrozenPrefixStore(store_path), min_messages=20, min_chars=2_000)
            old, _ = legacy._apply_parts_frozen(message)
            self.assertTrue(old["parts"][1]["functionResponse"]["response"]["frostbyte_mitm_summary"])
            current = PrefixRewriter(FrozenPrefixStore(store_path), min_messages=20, min_chars=2_000)
            result = current.apply([message])
            self.assertEqual(result["contents"][0]["parts"][1], message["parts"][1])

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

    def test_tail_eager_min_chars_preserves_medium_responses_and_zero_disables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            medium = "\n".join(f"line {i}: " + "x" * 40 for i in range(100))
            huge = "\n".join(f"line {i}: " + "x" * 40 for i in range(300)) + "\nAssertionError: fail"
            hist_med = [
                {"role": "user", "parts": [{"text": "Run"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "t"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": medium}}}]},
                {"role": "model", "parts": [{"text": "Next"}]},
            ]
            hist_huge = [
                {"role": "user", "parts": [{"text": "Run"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "t"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": huge}}}]},
                {"role": "model", "parts": [{"text": "Next"}]},
            ]

            # Default config (DEFAULT_TAIL_EAGER_MIN_CHARS == 0) keeps tail append-only to preserve server cache
            rw_default = self._rewriter(tmp, min_messages=3, tail_keep=2)
            r_default = rw_default.apply(hist_huge)
            self.assertFalse(r_default.get("tail_rewritten"))
            self.assertEqual(r_default["contents"][2]["parts"][0]["functionResponse"]["response"]["output"], huge)

            # Opt-in tail_eager_min_chars=6_000 preserves medium responses and condenses huge responses
            rw_opt_in = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen_opt_in.json"),
                min_messages=3,
                tail_keep=2,
                tail_eager_min_chars=6_000,
            )
            r_med = rw_opt_in.apply(hist_med)
            self.assertFalse(r_med.get("tail_rewritten"))
            self.assertEqual(r_med["contents"][2]["parts"][0]["functionResponse"]["response"]["output"], medium)

            r_huge = rw_opt_in.apply(hist_huge)
            self.assertTrue(r_huge.get("tail_rewritten"))
            self.assertLess(len(r_huge["contents"][2]["parts"][0]["functionResponse"]["response"]["output"]), len(huge))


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
                min_rewrite_savings_chars=0,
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

    def test_function_call_args_condensed_without_signature_and_preserved_with_signature(self) -> None:
        long_target = "\n".join(f"line {i}: val = {i}" for i in range(60))
        long_repl = "\n".join(f"new_line {i}: val = {i * 2}" for i in range(60)) + "\nAssertionError: guard"
        long_content = "\n".join(f"def fn_{i}(): return {i}" for i in range(70))
        long_code = "\n".join(f"print('item', {i})" for i in range(80))
        seg = [
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": "write_file",
                            "args": {
                                "Path": "src/new_mod.py",
                                "Content": long_content,
                            },
                        }
                    },
                    {
                        "functionCall": {
                            "name": "edit_file",
                            "args": {
                                "Path": "src/app.py",
                                "Target": long_target,
                                "Replacement": long_repl,
                            },
                        }
                    },
                    {
                        "functionCall": {
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "context-mode",
                                "ToolName": "ctx_execute",
                                "Arguments": {"language": "python", "code": long_code},
                            },
                        }
                    },
                    {
                        "thoughtSignature": "sig_abc",
                        "functionCall": {
                            "name": "edit_file",
                            "args": {"Path": "src/signed.py", "Replacement": long_repl},
                        },
                    },
                ],
            }
        ]
        # Default tier='content': condenses code & write_file.Content with semantic anchor, keeps edit_file.Target/Replacement intact
        out_content, raw_c, out_c = summarize_segment(seg, call_arg_budget=260, call_arg_tier="content")
        self.assertLess(out_c, raw_c * 0.75)
        parts_c = out_content[0]["parts"]
        wf0 = parts_c[0]["functionCall"]
        self.assertIn("[frostbyte: condensed path=new_mod.py", wf0["args"]["Content"])
        self.assertIn("sha256:", wf0["args"]["Content"])
        self.assertLessEqual(len(wf0["args"]["Content"]), 400)
        # edit_file Target/Replacement preserved in tier='content'
        self.assertEqual(parts_c[1]["functionCall"]["args"]["Target"], long_target)
        self.assertEqual(parts_c[1]["functionCall"]["args"]["Replacement"], long_repl)
        # Unsigned nested call_mcp_tool.Arguments.code condensed <= 260 with anchor
        fc_code = parts_c[2]["functionCall"]["args"]["Arguments"]["code"]
        self.assertIn("[frostbyte: condensed", fc_code)
        self.assertIn("sha256:", fc_code)
        self.assertLessEqual(len(fc_code), 260)
        # Signed functionCall untouched
        self.assertEqual(parts_c[3], seg[0]["parts"][3])

        # Determinism check (2x run byte-identical)
        out_content_2, _, _ = summarize_segment(seg, call_arg_budget=260, call_arg_tier="content")
        self.assertEqual(json.dumps(out_content), json.dumps(out_content_2))

        # Tier='safe': leaves Content & Target/Replacement untouched, condenses code only
        out_safe, _, _ = summarize_segment(seg, call_arg_budget=260, call_arg_tier="safe")
        self.assertEqual(out_safe[0]["parts"][0]["functionCall"]["args"]["Content"], long_content)
        self.assertLessEqual(len(out_safe[0]["parts"][2]["functionCall"]["args"]["Arguments"]["code"]), 260)

        # Tier='all': condenses Target & Replacement into semantic diff summary
        out_all, _, _ = summarize_segment(seg, call_arg_budget=260, call_arg_tier="all")
        fc_edit_all = out_all[0]["parts"][1]["functionCall"]
        self.assertEqual(fc_edit_all["args"]["Target"], "[see diff summary in Replacement]")
        self.assertIn("[frostbyte: diff path=app.py", fc_edit_all["args"]["Replacement"])
        self.assertLessEqual(len(fc_edit_all["args"]["Replacement"]), 650)
        self.assertIn("AssertionError", fc_edit_all["args"]["Replacement"])

        # Tier='off' or call_arg_budget=0 disables condensation
        out_off, _, _ = summarize_segment(seg, call_arg_budget=260, call_arg_tier="off")
        self.assertEqual(out_off, seg)
        out_disabled, _, _ = summarize_segment(seg, call_arg_budget=0)
        self.assertEqual(out_disabled, seg)

    def test_measure_reread_rate(self) -> None:
        contents = [
            {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"Path": "src/a.py"}}}]},
            {"role": "model", "parts": [{"functionCall": {"name": "write_file", "args": {"Path": "src/b.py", "Content": "x"}}}]},
            {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"Path": "src\\b.py"}}}]},
        ]
        m = measure_reread_rate(contents)
        self.assertEqual(m["written_files"], 1)
        self.assertEqual(m["total_reads"], 2)
        self.assertEqual(m["rereads_after_write"], 1)
        self.assertEqual(m["reread_rate"], 0.5)
        self.assertEqual(m["reread_paths"], ["src/b.py"])


class TestAutoCompactV2(unittest.TestCase):
    def _long_signed_history(self, n_cycles: int = 8) -> list[dict]:
        msgs: list[dict] = []
        sig = "sig_" + ("x" * 2000)
        noisy = "\n".join(f"compiling item {j} ... ok" for j in range(90)) + "\nAssertionError: keep_me\n"
        for i in range(n_cycles):
            msgs.append({"role": "user", "parts": [{"text": f"User task {i}: edit src/f{i}.py and test."}]})
            msgs.append({"role": "model", "parts": [
                {"text": f"Thinking {i}", "thought": True, "thoughtSignature": sig},
                {"functionCall": {"id": f"c_{i}_w", "name": "write_file", "args": {"Path": f"src/f{i}.py", "Content": f"def fn_{i}():\n    return {i}\n"}}},
            ]})
            msgs.append({"role": "user", "parts": [
                {"functionResponse": {"id": f"c_{i}_w", "name": "write_file", "response": {"output": "ok"}}},
            ]})
            msgs.append({"role": "model", "parts": [
                {"text": f"Thinking cmd {i}", "thought": True, "thoughtSignature": sig},
                {"functionCall": {"id": f"c_{i}_r", "name": "run_command", "args": {"CommandLine": f"pytest tests/t{i}.py"}}},
            ]})
            msgs.append({"role": "user", "parts": [
                {"functionResponse": {"id": f"c_{i}_r", "name": "run_command", "response": {"output": noisy}}},
            ]})
            msgs.append({"role": "model", "parts": [{"text": f"Task {i} verified: tests passed with 1 note."}]})
        return msgs

    def test_measure_contents_breakdown_and_fresh_user_turn(self) -> None:
        contents = [
            {"role": "user", "parts": [{"text": "hello"}]},
            {"role": "model", "parts": [
                {"text": "ponder", "thought": True, "thoughtSignature": "abc123"},
                {"thought_signature": "xyz", "functionCall": {"name": "read_file", "args": {"Path": "a.py"}}},
            ]},
            {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "1234"}}}]},
        ]
        bd = measure_contents_breakdown(contents)
        self.assertEqual(bd["thought_signature_count"], 2)
        self.assertEqual(bd["thought_signature_chars"], 9)
        self.assertEqual(bd["thought_text_chars"], 6)
        self.assertEqual(bd["text_chars"], 5)
        self.assertGreater(bd["function_call_chars"], 0)
        self.assertGreater(bd["function_response_chars"], 0)

        self.assertTrue(is_fresh_user_text_turn({"role": "user", "parts": [{"text": "next task"}]}))
        self.assertFalse(is_fresh_user_text_turn({"role": "user", "parts": [{"text": "   "}]}))
        self.assertFalse(is_fresh_user_text_turn({"role": "model", "parts": [{"text": "reply"}]}))
        self.assertFalse(is_fresh_user_text_turn({"role": "user", "parts": [{"functionResponse": {"name": "x", "response": {}}}]}))

    def test_auto_compact_off_by_default_even_with_compact_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_eager_min_chars=6_000,
            )
            hist = self._long_signed_history(5) + [{"role": "user", "parts": [{"text": "final ask"}]}]
            res = rw.apply(
                hist,
                auto_compact=False,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=10,
                compact_min_chars=1000,
            )
            self.assertFalse(res["compacted"])
            self.assertEqual(res["compact_boundary"], 0)

    def test_auto_compact_waits_for_fresh_user_turn_and_preserves_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_eager_min_chars=6_000,
            )
            base = self._long_signed_history(4)  # 24 msgs, ends on model text
            # Append incomplete tool loop (model call + user functionResponse): MUST NOT compact mid-loop!
            mid_loop = base + [
                {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": "a.py"}}}]},
            ]
            r_mid = rw.apply(
                mid_loop,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=10,
                compact_min_chars=5000,
            )
            self.assertFalse(r_mid["compacted"])

            # Complete that turn, then start a new fresh user text turn -> triggers Epoch 1!
            done_turn = mid_loop + [{"role": "model", "parts": [{"text": "Listed a.py."}]}]
            fresh_req = done_turn + [{"role": "user", "parts": [{"text": "Now implement feature X"}]}]
            r1 = rw.apply(
                fresh_req,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=10,
                compact_min_chars=5000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r1["compacted"])
            self.assertTrue(r1["compact_fresh"])
            out1 = r1["contents"]
            self.assertEqual(len(out1), 3)
            self.assertEqual([m["role"] for m in out1], ["user", "model", "user"])
            self.assertIn("[FROSTBYTE_AUTO_COMPACT", out1[0]["parts"][0]["text"])
            self.assertIn("## Files Modified & Read", out1[0]["parts"][0]["text"])
            self.assertEqual(measure_contents_breakdown(out1)["thought_signature_count"], 0)
            pair_snapshot = json.dumps(out1[:2])

            # Subsequent tool loop turns reuse frozen Epoch 1 verbatim and condense post-epoch noisy run_command
            big_noise = "\n".join(f"log line {k}: compiling step_module" for k in range(400)) + "\nAssertionError: boom"
            step2 = fresh_req + [
                {"role": "model", "parts": [{"thoughtSignature": "sig_new", "functionCall": {"name": "run_command", "args": {"CommandLine": "pytest"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": big_noise}}}]},
            ]
            r2 = rw.apply(
                step2,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=10,
                compact_min_chars=5000,
            )
            self.assertTrue(r2["compacted"])
            self.assertFalse(r2["compact_fresh"])
            self.assertEqual(json.dumps(r2["contents"][:2]), pair_snapshot)
            # Latest tool result (contents[-1]) must arrive raw on first turn
            self.assertEqual(r2["contents"][-1]["parts"][0]["functionResponse"]["response"]["output"], big_noise)

            step3 = step2 + [
                {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"Path": "src/x.py"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "x=1"}}}]},
            ]
            r3 = rw.apply(
                step3,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=10,
                compact_min_chars=5000,
            )
            self.assertTrue(r3["compacted"])
            self.assertTrue(r3.get("tail_rewritten"))
            self.assertEqual(json.dumps(r3["contents"][:2]), pair_snapshot)
            # Old run_command output in post-epoch tail (idx 4: summary=0, ack=1, req=2, model=3, fr=4) is condensed
            condensed_out = r3["contents"][4]["parts"][0]["functionResponse"]["response"]["output"]
            self.assertLess(len(condensed_out), len(big_noise))
            self.assertIn("AssertionError", condensed_out)

    def test_auto_compact_rejects_unfinished_tool_turn_before_new_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_eager_min_chars=6_000,
            )
            base = self._long_signed_history(3)
            call = {"role": "model", "parts": [
                {"thoughtSignature": "active_sig", "functionCall": {"id": "pending", "name": "run_command", "args": {"CommandLine": "pytest"}}}
            ]}
            response = {"role": "user", "parts": [
                {"functionResponse": {"id": "pending", "name": "run_command", "response": {"output": "done"}}}
            ]}
            new_user = {"role": "user", "parts": [{"text": "New task"}]}
            interrupted = rw.apply(
                base + [call, response, new_user],
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=10,
                compact_min_chars=999_999,
            )
            self.assertFalse(interrupted["compacted"])
            unpaired = rw.apply(
                base + [call, {"role": "model", "parts": [{"text": "Done"}]}, new_user],
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=10,
                compact_min_chars=999_999,
            )
            self.assertFalse(unpaired["compacted"])
            mismatched = rw.apply(
                base + [call, {"role": "user", "parts": [{"functionResponse": {
                    "id": "other", "name": "run_command", "response": {"output": "done"}
                }}]}, {"role": "model", "parts": [{"text": "Done"}]}, new_user],
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=10,
                compact_min_chars=999_999,
            )
            self.assertFalse(mismatched["compacted"])

    def test_auto_compact_keeps_latest_write_anchor_when_budget_is_full(self) -> None:
        segment = []
        for i in range(100):
            path = f"src/file_{i:03}.py"
            segment.extend([
                {"role": "user", "parts": [{"text": f"Edit {path}"}]},
                {"role": "model", "parts": [{"functionCall": {
                    "name": "write_file", "args": {"Path": path, "Content": "x" * 200}
                }}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "write_file", "response": {"output": "ok"}}}]},
                {"role": "model", "parts": [{"text": "Done"}]},
            ])
        pair, _ = build_compaction_pair(segment, budget=12_000)
        files_section = pair[0]["parts"][0]["text"].split("## Files Modified & Read", 1)[1]
        self.assertIn("src/file_099.py", files_section)
        self.assertIn("sha256:", next(line for line in files_section.splitlines() if "src/file_099.py" in line))

    def test_auto_compact_keeps_latest_command_outcome_when_budget_is_full(self) -> None:
        segment = []
        for i in range(30):
            segment.extend([
                {"role": "user", "parts": [{"text": f"Run check {i}"}]},
                {"role": "model", "parts": [{"functionCall": {
                    "name": "run_command", "args": {"CommandLine": f"check-{i:02}"}
                }}]},
                {"role": "user", "parts": [{"functionResponse": {
                    "name": "run_command", "response": {"output": f"RESULT-{i:02} " + "x" * 300}
                }}]},
                {"role": "model", "parts": [{"text": "Done"}]},
            ])
        pair, _ = build_compaction_pair(segment, budget=12_000)
        commands_section = pair[0]["parts"][0]["text"].split("## Commands & Outcomes", 1)[1]
        self.assertIn("check-29", commands_section)

    def test_auto_compact_keeps_latest_user_request_when_budget_is_full(self) -> None:
        segment = [
            {"role": "user", "parts": [{"text": f"Task {i:02}: " + "x" * 240}]}
            for i in range(100)
        ]
        pair, _ = build_compaction_pair(segment, budget=2_000)
        requests_section = pair[0]["parts"][0]["text"].split("## User Requests", 1)[1]
        self.assertIn("Task 99", requests_section)

    def test_auto_compact_composite_key_isolation_and_multi_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_eager_min_chars=6_000,
            )
            h1 = self._long_signed_history(3) + [{"role": "user", "parts": [{"text": "turn A"}]}]  # 19 msgs
            r_a = rw.apply(
                h1,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfgA",
                compact_min_messages=12,
                compact_min_chars=5_000,
                compact_summary_budget=8_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r_a["compacted"])
            self.assertEqual(r_a["compact_boundary"], 18)

            # Mid-tool-loop config hash drift reuses Epoch 1 without dropping compaction or corrupting loop
            mid_drift = h1 + [
                {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "pwd"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": "/tmp"}}}]},
            ]
            r_drift = rw.apply(
                mid_drift,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfgB",
                compact_min_messages=12,
                compact_min_chars=5_000,
                compact_summary_budget=8_000,
            )
            self.assertTrue(r_drift["compacted"])
            self.assertEqual(r_drift["compact_boundary"], 18)

            # Different model stays isolated
            r_other_model = rw.apply(
                mid_drift,
                auto_compact=True,
                model="gemini-4-other",
                context_config_hash="cfgA",
                compact_min_messages=12,
                compact_min_chars=5_000,
                compact_summary_budget=8_000,
            )
            self.assertFalse(r_other_model["compacted"])

            # Advancing >= compact_min_messages past Epoch 1 on a fresh user text turn triggers Epoch 2
            h2 = mid_drift + [
                {"role": "model", "parts": [{"text": "done pwd"}]},
            ] + self._long_signed_history(2) + [{"role": "user", "parts": [{"text": "turn B"}]}]
            r_epoch2 = rw.apply(
                h2,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfgB",
                compact_min_messages=12,
                compact_min_chars=5_000,
                compact_summary_budget=8_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r_epoch2["compacted"])
            self.assertTrue(r_epoch2["compact_extended"])
            self.assertGreater(r_epoch2["compact_boundary"], 18)

            # Oscillating back to cfgA must keep Epoch 2 instead of regressing to Epoch 1 (k=18)
            r_osc = rw.apply(
                h2 + [{"role": "model", "parts": [{"text": "next"}]}],
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfgA",
                compact_min_messages=12,
                compact_min_chars=5_000,
                compact_summary_budget=8_000,
            )
            self.assertTrue(r_osc["compacted"])
            self.assertEqual(r_osc["compact_boundary"], r_epoch2["compact_boundary"])

    def test_llm_compaction_prompt_and_pair_helpers(self) -> None:
        seg = self._long_signed_history(2)
        long_reply = ("HEAD_MARKER " + ("x" * 2600) + " TAIL_VERIFICATION_MARKER")
        seg_with_long = [*seg, {"role": "model", "parts": [{"text": long_reply}]}]
        prompt = build_llm_compaction_prompt(seg_with_long, budget=8_000)
        self.assertIn("Extracted Signals", prompt)
        self.assertIn("Conversation Excerpts", prompt)
        self.assertIn("Root Causes, Findings & Metrics", prompt)
        self.assertIn("Exact Files & Symbols Modified / Verified", prompt)
        self.assertIn("[IMPLEMENTED]", prompt)
        self.assertIn("[PROPOSED - NOT YET IMPLEMENTED]", prompt)
        self.assertIn("HEAD_MARKER", prompt)
        self.assertIn("TAIL_VERIFICATION_MARKER", prompt)
        prior_prompt = build_llm_compaction_prompt(seg, budget=8_000, prior_summary="Old verified facts.")
        self.assertIn("Prior State Handoff", prior_prompt)
        self.assertIn("Root Causes, Findings & Metrics", prior_prompt)
        pair, stats = build_llm_compaction_pair("Narrative summary of state.", seg, budget=2_000)
        self.assertEqual([m["role"] for m in pair], ["user", "model"])
        self.assertIn("[FROSTBYTE_AUTO_COMPACT format=v2.1 mode=llm", pair[0]["parts"][0]["text"])
        self.assertIn("Narrative summary of state.", pair[0]["parts"][0]["text"])
        self.assertGreater(stats["raw_chars"], stats["out_chars"])

    def test_llm_compaction_downgrades_false_implemented_tags_and_preserves_prior_state(self) -> None:
        read_only_seg = [
            {"role": "user", "parts": [{"text": "Give me 5 optimization ideas for frostbyte"}]},
            {"role": "model", "parts": [
                {"functionCall": {"id": "r1", "name": "read_file", "args": {"Path": "src/frostbyte/mitm_summarizer.py"}}}
            ]},
            {"role": "user", "parts": [
                {"functionResponse": {"id": "r1", "name": "read_file", "response": {"output": "def verify_compact(): pass"}}}
            ]},
            {"role": "model", "parts": [{"text": "1. Cooldown & Boundary Guard on verify_compact."}]},
        ]
        prompt = build_llm_compaction_prompt(read_only_seg, budget=8_000)
        self.assertIn("Write-tool edits in this segment: NONE", prompt)

        hallucinated = (
            "## Architectural & Design Decisions\n"
            "- 1. **[IMPLEMENTED] Cooldown & Boundary Guard**: Added cooldown in `src/frostbyte/mitm_summarizer.py`.\n"
            "\n"
            "## Exact Files & Symbols Modified / Verified\n"
            "- `src/frostbyte/mitm_summarizer.py`: Verified `verify_compact`.\n"
        )
        pair, stats = build_llm_compaction_pair(
            hallucinated,
            read_only_seg,
            budget=8_000,
            segment=read_only_seg,
        )
        out_text = pair[0]["parts"][0]["text"]
        self.assertEqual(stats["downgraded_implemented_tags"], 1)
        self.assertNotIn("[IMPLEMENTED]", out_text)
        self.assertIn("[PROPOSED - NOT YET IMPLEMENTED]", out_text)
        self.assertIn("Modified files: none (read-only / analysis segment", out_text)

        # Multi-epoch carryover: keep prior [IMPLEMENTED], keep prior [PROPOSED], downgrade new unedited claims.
        prior_summary = (
            "## Architectural & Design Decisions\n"
            "- **[IMPLEMENTED] Per-Session Isolation**: Indexed `_session_cache_snap` in `src/frostbyte/mitm_pipeline.py`.\n"
            "- **[PROPOSED - NOT YET IMPLEMENTED] Speculative Pre-Compaction**: Schedule background worker in `src/frostbyte/epoch_compactor.py`.\n"
        )
        multi_epoch_llm_out = (
            "## Architectural & Design Decisions\n"
            "- **[IMPLEMENTED] Per-Session Isolation**: Indexed `_session_cache_snap` in `src/frostbyte/mitm_pipeline.py`.\n"
            "- **[IMPLEMENTED] Speculative Pre-Compaction**: Schedule background worker in `src/frostbyte/epoch_compactor.py`.\n"
            "- **[IMPLEMENTED] Cooldown & Boundary Guard**: Added cooldown in `src/frostbyte/mitm_summarizer.py`.\n"
        )
        sanitized = sanitize_llm_compaction_summary(
            multi_epoch_llm_out,
            segment=read_only_seg,
            prior_summary=prior_summary,
        )
        lines = sanitized.splitlines()
        self.assertIn("[IMPLEMENTED] Per-Session Isolation", lines[1])
        self.assertIn("[PROPOSED - NOT YET IMPLEMENTED] Speculative Pre-Compaction", lines[2])
        self.assertIn("[PROPOSED - NOT YET IMPLEMENTED] Cooldown & Boundary Guard", lines[3])

        # Mixed segment: only a.py edited, b.py only read -> b.py claim downgraded, a.py kept.
        mixed_seg = [
            {"role": "user", "parts": [{"text": "Edit a.py and brainstorm b.py"}]},
            {"role": "model", "parts": [
                {"functionCall": {"id": "w1", "name": "edit_file", "args": {"Path": "src/a.py", "Target": "x", "Replacement": "y"}}},
                {"functionCall": {"id": "r2", "name": "read_file", "args": {"Path": "src/b.py"}}},
            ]},
            {"role": "user", "parts": [
                {"functionResponse": {"id": "w1", "name": "edit_file", "response": {"output": "ok"}}},
                {"functionResponse": {"id": "r2", "name": "read_file", "response": {"output": "def b(): pass"}}},
            ]},
        ]
        mixed_llm_out = (
            "## Architectural & Design Decisions\n"
            "- **[IMPLEMENTED] Fix A**: Updated `src/a.py`.\n"
            "- **[IMPLEMENTED] Idea B**: Planned refactor for `src/b.py`.\n"
        )
        mixed_sanitized = sanitize_llm_compaction_summary(mixed_llm_out, segment=mixed_seg)
        self.assertIn("[IMPLEMENTED] Fix A", mixed_sanitized)
        self.assertIn("[PROPOSED - NOT YET IMPLEMENTED] Idea B", mixed_sanitized)

    def test_consolidate_prior_epoch_state_keeps_proposed_out_of_file_entries(self) -> None:
        prior = (
            "## User Requests\n"
            "- Optimize cache\n\n"
            "## Exact Files & Symbols Modified / Verified\n"
            "- `src/a.py` (syms=[foo])\n\n"
            "## Architectural & Design Decisions\n"
            "- **[IMPLEMENTED] Fix A**: Updated `src/a.py`.\n"
            "- **[PROPOSED - NOT YET IMPLEMENTED] Idea B**: Pending in `src/b.py` (read_syms=[bar]).\n"
        )
        consolidated = consolidate_prior_epoch_state(prior, budget=2_000, chain_depth=6)
        self.assertIn("### Prior Open & Proposed Tasks", consolidated)
        self.assertIn("[PROPOSED - NOT YET IMPLEMENTED] Idea B", consolidated)
        files_idx = consolidated.index("### Prior Files")
        prop_idx = consolidated.index("### Prior Open & Proposed Tasks")
        self.assertGreater(prop_idx, files_idx)
        self.assertNotIn("Idea B", consolidated[files_idx:prop_idx])

    def test_min_rewrite_savings_skips_small_and_zero_savings_rewrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                tail_keep=2,
                min_messages=4,
            )
            # Small history whose rewrite saves < 16k chars must be skipped to preserve server cache
            small_hist = fixed_history(2)  # 7 messages (>= min_messages=4), saves < 16k chars
            r_small = rw.apply(small_hist)
            self.assertTrue(r_small.get("skipped"))
            self.assertFalse(r_small["fresh"])
            self.assertEqual(r_small["contents"], small_hist)

            # Large history (>=16k savings) freezes once, then small extension (<16k savings) holds boundary
            large_hist = fixed_history(12)
            r_large = rw.apply(large_hist)
            self.assertTrue(r_large["fresh"])
            b1 = r_large["boundary"]
            r_ext = rw.apply(
                large_hist + [{"role": "user", "parts": [{"text": "ok"}]} for _ in range(25)]
            )
            self.assertFalse(r_ext["extended"])
            self.assertEqual(r_ext["boundary"], b1)

    def test_pre_compact_defers_prefix_rewrite_until_compact_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_keep=2,
                min_messages=4,
                min_rewrite_savings_chars=0,
            )
            # Mid-tool-loop (< compact_min_messages=40, < 1.5 * compact_min_chars=150_000):
            # auto_compact cannot fire yet, and _apply_prefix is deferred so server cache stays unbroken.
            hist = fixed_history(8)  # 25 messages, ends with functionResponse
            res = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=40,
                compact_min_chars=100_000,
            )
            self.assertFalse(res["compacted"])
            self.assertTrue(res.get("skipped"))
            self.assertFalse(res["fresh"])
            self.assertEqual(res["contents"], hist)

    def test_tail_eager_skips_low_reduction_response(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Custom condenser shrinks only ~10% (< 50% required) -> tail_rewritten must stay False
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                min_messages=3,
                tail_keep=2,
                tail_eager_min_chars=6_000,
                condense_fn=lambda text, _b: text[: int(len(text) * 0.9)],
            )
            big = "x" * 14_000
            hist = [
                {"role": "user", "parts": [{"text": "Run"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "t"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": big}}}]},
                {"role": "model", "parts": [{"text": "Next"}]},
            ]
            res = rw.apply(hist)
            self.assertFalse(res.get("tail_rewritten"))
            self.assertEqual(res["contents"][2]["parts"][0]["functionResponse"]["response"]["output"], big)

    def test_condense_helper_contents_trims_oversized_single_turn(self) -> None:
        small = [{"role": "user", "parts": [{"text": "short helper prompt"}]}]
        out_s, raw_s, outc_s = condense_helper_contents(small, max_bytes=32_768)
        self.assertEqual((out_s, raw_s, outc_s), (small, 0, 0))

        head = "SYSTEM_INSTRUCTIONS: classify trajectory\n"
        middle = "\n".join(f"turn {i}: verbose log payload " + ("x" * 80) for i in range(600))
        tail = "\nQUESTION: return JSON {ok: bool}"
        big = [{"role": "user", "parts": [{"text": head + middle + tail}]}]
        out_b, raw_b, outc_b = condense_helper_contents(big, max_bytes=8_192)
        self.assertGreater(raw_b, outc_b)
        self.assertLessEqual(len(out_b[0]["parts"][0]["text"].encode("utf-8")), 8_192)
        self.assertIn("SYSTEM_INSTRUCTIONS", out_b[0]["parts"][0]["text"])
        self.assertIn("QUESTION: return JSON", out_b[0]["parts"][0]["text"])

    def test_condense_helper_contents_default_catches_medium_helper(self) -> None:
        head = "SYSTEM_INSTRUCTIONS: summarize\n"
        middle = "\n".join(f"line {i}: " + ("y" * 90) for i in range(110))  # ~11 KB
        tail = "\nRETURN: title"
        med = [{"role": "user", "parts": [{"text": head + middle + tail}]}]
        out_m, raw_m, outc_m = condense_helper_contents(med)
        self.assertGreater(raw_m - outc_m, 1_024)
        self.assertLessEqual(len(out_m[0]["parts"][0]["text"].encode("utf-8")), 3_072)

    def test_condense_helper_contents_supports_short_multi_turn_preserving_newest(self) -> None:
        head = "CTX_START\n"
        middle = "\n".join(f"context row {i}: " + ("z" * 100) for i in range(250))  # ~28 KB
        tail = "\nCTX_END"
        newest_prompt = "Summarize what changed in the latest diff."
        multi = [
            {"role": "user", "parts": [{"text": head + middle + tail}]},
            {"role": "model", "parts": [{"text": "Searching files..."}]},
            {"role": "user", "parts": [{"text": "More context: " + ("w" * 4_000)}]},
            {"role": "user", "parts": [{"text": newest_prompt}]},
        ]
        out_m, raw_m, outc_m = condense_helper_contents(multi, max_bytes=6_144)
        self.assertGreater(raw_m, outc_m)
        self.assertEqual(out_m[-1]["parts"][0]["text"], newest_prompt)
        total_out_bytes = sum(len(p["text"].encode("utf-8")) for msg in out_m for p in msg["parts"])
        self.assertLessEqual(total_out_bytes, 6_144)

        too_many = [{"role": "user", "parts": [{"text": "x" * 20_000}]} for _ in range(7)]
        out_skip, raw_skip, outc_skip = condense_helper_contents(too_many, max_bytes=6_144)
        self.assertEqual((out_skip, raw_skip, outc_skip), (too_many, 0, 0))

    def test_large_mid_tool_loop_falls_back_to_prefix_even_with_high_compact_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_keep=2,
                min_messages=4,
                min_rewrite_savings_chars=0,
            )
            # Mid-tool-loop slightly above compact_min_chars (100k < 160k headroom) stays deferred
            mid_hist = [
                {"role": "user", "parts": [{"text": f"Step {i}: " + ("a" * 10_000)}]}
                for i in range(10)
            ]
            mid_hist.append({"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"Path": "a.py"}}}]})
            mid_hist.append({"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "ok"}}}]})
            r_mid = rw.apply(
                mid_hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=28,
                compact_min_chars=80_000,
            )
            self.assertFalse(r_mid["compacted"])
            self.assertTrue(r_mid.get("skipped"))
            self.assertFalse(r_mid["fresh"])

            # Runaway mid-tool-loop (>= 2 * DEFAULT_COMPACT_MIN_CHARS = 320k) falls back to _apply_prefix
            big_hist = [
                {"role": "user", "parts": [{"text": f"Step {i}: " + ("a" * 10_000)}]}
                for i in range(34)
            ]  # ~340k chars (>= 320k), mid-loop
            big_hist.append({"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"Path": "a.py"}}}]})
            big_hist.append({"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "ok"}}}]})
            res = rw.apply(
                big_hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=120,
                compact_min_chars=500_000,
            )
            self.assertFalse(res["compacted"])
            self.assertTrue(res["fresh"])
            self.assertGreater(res["boundary"], 0)

    def test_addon_inline_llm_compact_avoids_second_cache_miss(self) -> None:
        import asyncio
        import importlib.util
        import os
        from unittest.mock import patch

        addon_path = Path(__file__).resolve().parents[1] / "tools" / "mitm" / "frostbyte_mitm_addon.py"
        spec = importlib.util.spec_from_file_location("frostbyte_mitm_addon_test", addon_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"LOCALAPPDATA": tmp, "FROSTBYTE_DATA_DIR": str(Path(tmp) / "frostbyte"),
                                                                      "FROSTBYTE_MITM_DIR": str(Path(tmp) / "frostbyte" / "mitm")}):
            spec.loader.exec_module(mod)
            addon = mod.FrostByteMitmAddon()
            addon.compact_mode = "llm_fallback"
            addon.auto_compact = True
            addon.compactor_priority = "frostbyte_first"
            addon.compact_min_messages = 10
            addon.compact_min_chars = 5_000
            addon.compact_keep_recent_turns = 0

            hist = self._long_signed_history(3) + [{"role": "user", "parts": [{"text": "New task"}]}]

            class _FakeHeaders(dict):
                pass

            class _FakeReq:
                def __init__(self, payload: dict) -> None:
                    self.method = "POST"
                    self.pretty_host = "daily-cloudcode-pa.googleapis.com"
                    self.pretty_url = "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent"
                    self.path = "/v1internal:streamGenerateContent"
                    self.headers = _FakeHeaders({"content-type": "application/json"})
                    self._text = json.dumps(payload)
                    self.raw_content = self._text.encode("utf-8")

                def get_text(self) -> str:
                    return self._text

                def set_text(self, t: str) -> None:
                    self._text = t
                    self.raw_content = t.encode("utf-8")

            class _FakeFlow:
                def __init__(self, payload: dict) -> None:
                    self.request = _FakeReq(payload)
                    self.metadata: dict = {}

            llm_pair, llm_stats = build_llm_compaction_pair("INLINE_LLM_STATE", hist[:-1], budget=2_000)

            def _fake_try_llm(**kwargs):
                addon.rewriter.compact_store.put(
                    kwargs["epoch_key"],
                    kwargs["target"],
                    llm_pair,
                    raw_chars=int(llm_stats["raw_chars"]),
                    out_chars=int(llm_stats["out_chars"]),
                )
                return llm_pair, llm_stats

            flow1 = _FakeFlow({"model": "gemini-4-neon", "request": {"contents": hist}})
            with patch.object(addon.pipeline, "_try_llm_compact", side_effect=_fake_try_llm) as mock_llm:
                asyncio.run(addon.request(flow1))
                self.assertEqual(mock_llm.call_count, 1)

            sent1 = json.loads(flow1.request.get_text())["request"]["contents"]
            self.assertIn("INLINE_LLM_STATE", sent1[0]["parts"][0]["text"])
            self.assertEqual(addon.stats["out_chars"], int(llm_stats["out_chars"]))
            self.assertEqual(
                addon.stats["compact_chars_saved"],
                int(llm_stats["raw_chars"]) - int(llm_stats["out_chars"]),
            )
            ledger_rows = [
                json.loads(line)
                for line in (Path(tmp) / "frostbyte" / "mitm" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(ledger_rows[0]["out_chars"], int(llm_stats["out_chars"]))
            self.assertEqual(ledger_rows[0]["compact_out_chars"], int(llm_stats["out_chars"]))

            # Next turn reuses the exact same LLM pair byte-for-byte (no second cache miss)
            hist2 = hist + [{"role": "model", "parts": [{"text": "ack"}]}]
            flow2 = _FakeFlow({"model": "gemini-4-neon", "request": {"contents": hist2}})
            asyncio.run(addon.request(flow2))
            sent2 = json.loads(flow2.request.get_text())["request"]["contents"]
            self.assertEqual(sent2[:2], sent1[:2])

            # Fallback case: on timeout/error, deterministic pair is kept and never mutated on later turns
            flow_fb1 = _FakeFlow({"model": "gemini-4-hydrogen", "request": {"contents": hist}})
            with patch.object(addon, "_try_llm_compact", return_value=None) as mock_fb:
                asyncio.run(addon.request(flow_fb1))
                self.assertEqual(mock_fb.call_count, 1)
            sent_fb1 = json.loads(flow_fb1.request.get_text())["request"]["contents"]
            self.assertIn("[FROSTBYTE_AUTO_COMPACT", sent_fb1[0]["parts"][0]["text"])
            flow_fb2 = _FakeFlow({"model": "gemini-4-hydrogen", "request": {"contents": hist2}})
            with patch.object(addon, "_try_llm_compact") as mock_fb2:
                asyncio.run(addon.request(flow_fb2))
                self.assertEqual(mock_fb2.call_count, 0)
            sent_fb2 = json.loads(flow_fb2.request.get_text())["request"]["contents"]
            self.assertEqual(sent_fb2[:2], sent_fb1[:2])

    def test_auto_compact_applies_tail_eager_on_compact_turn_no_double_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_eager_min_chars=6_000,
            )
            big_out = "\n".join(f"compiling unit_{i} ... ok" for i in range(400)) + "\nAssertionError: keep"
            recent_turn = [
                {"role": "user", "parts": [{"text": "Run tests now"}]},
                {"role": "model", "parts": [{"functionCall": {"id": "c_tail", "name": "run_command", "args": {"CommandLine": "pytest"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "c_tail", "name": "run_command", "response": {"output": big_out}}}]},
                {"role": "model", "parts": [{"text": "Tests failed at AssertionError."}]},
            ]
            hist = self._long_signed_history(3) + recent_turn + [{"role": "user", "parts": [{"text": "Fix it"}]}]
            r1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=10,
                compact_min_chars=5_000,
                compact_keep_recent_turns=1,
            )
            self.assertTrue(r1["compacted"])
            self.assertTrue(r1["compact_fresh"])
            self.assertTrue(r1.get("tail_rewritten"))
            kept_prefix_len = len(r1["contents"]) - 1

            # Next turn must keep the exact same eager-condensed tail prefix (no second cache bust)
            hist2 = hist + [{"role": "model", "parts": [{"text": "Fixing now."}]}]
            r2 = rw.apply(
                hist2,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=10,
                compact_min_chars=5_000,
                compact_keep_recent_turns=1,
            )
            self.assertTrue(r2["compacted"])
            self.assertFalse(r2["compact_fresh"])
            self.assertEqual(r2["contents"][:kept_prefix_len], r1["contents"][:kept_prefix_len])

    def test_auto_compact_respects_step_gate_and_wire_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_eager_min_chars=6_000,
                rewrite_bust_ratio=1.25,
            )
            # 1) Few huge messages (< min_step_msgs = max(8, 60//3) = 20) must NOT trigger early epoch bust
            #    when below runaway threshold (max(100_000*2, 320_000) = 320k).
            few_huge = []
            for i in range(3):
                few_huge.extend([
                    {"role": "user", "parts": [{"text": f"Check {i}"}]},
                    {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"Path": f"f{i}.py"}}}]},
                    {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "x" * 45_000}}}]},
                    {"role": "model", "parts": [{"text": "Read done."}]},
                ])
            few_huge.append({"role": "user", "parts": [{"text": "Next"}]})  # 13 msgs, ~135k raw chars
            r_small_step = rw.apply(
                few_huge,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=60,
                compact_min_chars=100_000,
                compact_keep_recent_turns=0,
            )
            self.assertFalse(r_small_step["compacted"])

            # 2) Post-epoch suffix already compressed by _apply_suffix_prefix below compact_min_chars wire size
            #    must NOT re-compact solely because raw contents exceeded compact_min_chars.
            epoch1_hist = self._long_signed_history(4) + [{"role": "user", "parts": [{"text": "Start E1"}]}]
            r_e1 = rw.apply(
                epoch1_hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=10,
                compact_min_chars=5_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r_e1["compacted"])
            b1 = r_e1["compact_boundary"]

            # Seed frozen suffix compression inside Epoch 1 with noisy outputs (~110k raw -> small wire)
            heavy_turns = []
            for j in range(7):
                heavy_turns.extend([
                    {"role": "model", "parts": [{"thoughtSignature": "sig_" + ("y" * 2000), "functionCall": {"name": "run_command", "args": {"CommandLine": f"cmd_{j}"}}}]},
                    {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": "\n".join(f"line {k}: ok" for k in range(800))}}}]},
                    {"role": "model", "parts": [{"text": f"Step {j} ok."}]},
                    {"role": "user", "parts": [{"text": f"Continue {j}"}]},
                ])
            h_suffix = epoch1_hist + heavy_turns[:-1]
            # High compact_min_chars during suffix warm-up freezes suffix prefix
            r_warm = rw.apply(
                h_suffix,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=100,
                compact_min_chars=500_000,
                compact_keep_recent_turns=0,
            )
            self.assertEqual(r_warm["compact_boundary"], b1)
            self.assertTrue(r_warm["fresh"])

            # Now on next fresh turn, raw suffix > 100k chars, but wire suffix is much smaller -> holds Epoch 1!
            h_next = h_suffix + [heavy_turns[-1]]
            r_hold = rw.apply(
                h_next,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=100,
                compact_min_chars=100_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r_hold["compacted"])
            self.assertEqual(r_hold["compact_boundary"], b1)

    def test_addon_isolates_native_checkpoint_from_stores_and_cache_stats(self) -> None:
        import asyncio
        import importlib.util
        import os
        import sys
        from unittest.mock import patch

        root = Path(__file__).resolve().parents[1]
        addon_path = root / "tools" / "mitm" / "frostbyte_mitm_addon.py"
        spec = importlib.util.spec_from_file_location("frostbyte_mitm_addon_cp_test", addon_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"LOCALAPPDATA": tmp, "FROSTBYTE_DATA_DIR": str(Path(tmp) / "frostbyte"),
                                                                      "FROSTBYTE_MITM_DIR": str(Path(tmp) / "frostbyte" / "mitm")}):
            spec.loader.exec_module(mod)
            addon = mod.FrostByteMitmAddon()
            addon.auto_compact = True
            addon.frostshield_enabled = False
            addon.compact_min_messages = 10
            addon.compact_min_chars = 5_000

            hist = self._long_signed_history(3) + [{
                "role": "user",
                "parts": [{
                    "text": (
                        "You have been working on the task described above.\n"
                        "Write a continuation summary.\n"
                        "Wrap your response in <summary></summary> tags."
                    )
                }],
            }]

            class _FakeHeaders(dict):
                pass

            class _FakeReq:
                def __init__(self, payload: dict) -> None:
                    self.method = "POST"
                    self.pretty_host = "daily-cloudcode-pa.googleapis.com"
                    self.pretty_url = "https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent"
                    self.path = "/v1internal:generateContent"
                    self.headers = _FakeHeaders({"content-type": "application/json"})
                    self._text = json.dumps(payload)
                    self.raw_content = self._text.encode("utf-8")

                def get_text(self) -> str:
                    return self._text

                def set_text(self, t: str) -> None:
                    self._text = t
                    self.raw_content = t.encode("utf-8")

            class _FakeResp:
                def __init__(self, payload: dict) -> None:
                    self.status_code = 200
                    self.headers = _FakeHeaders({"content-type": "application/json"})
                    self.raw_content = json.dumps(payload).encode("utf-8")

            class _FakeFlow:
                def __init__(self, payload: dict) -> None:
                    self.request = _FakeReq(payload)
                    self.response = _FakeResp({
                        "response": {
                            "usageMetadata": {
                                "promptTokenCount": 50_000,
                                "cachedContentTokenCount": 0,
                                "candidatesTokenCount": 300,
                                "totalTokenCount": 50_300,
                            },
                            "modelVersion": "gemini-2.5-flash-lite",
                        }
                    })
                    self.metadata: dict = {}

            flow = _FakeFlow({
                "model": "gemini-4-hydrogen",
                "request": {
                    "contents": hist,
                    "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}},
                },
            })
            asyncio.run(addon.request(flow))
            addon.response(flow)

            # Stores remain unpolluted and request metadata is tagged as checkpoint
            self.assertEqual(addon.rewriter.store.entries(), [])
            self.assertEqual(addon.rewriter.compact_store.entries(), [])
            self.assertTrue(flow.metadata["frostbyte_req"]["is_checkpoint"])
            self.assertEqual(flow.metadata["frostbyte_req"]["turn_kind"], "checkpoint")
            self.assertFalse(flow.metadata["frostbyte_req"]["mitm_rewritten"])

            # Usage row is recorded with is_checkpoint=True and excluded from analyze_cache main stats
            usage_rows = [
                json.loads(line)
                for line in (Path(tmp) / "frostbyte" / "mitm" / "usage.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(usage_rows), 1)
            self.assertTrue(usage_rows[0]["is_checkpoint"])

            sys.path.insert(0, str(root / "tools"))
            try:
                import analyze_cache
                res = analyze_cache.analyze(usage_rows, [], 300)
                self.assertEqual(res["tot"]["turns"], 0)
            finally:
                sys.path.pop(0)

    def test_apply_computes_prefix_hashes_once_per_call(self) -> None:
        from unittest.mock import patch
        import frostbyte.mitm_summarizer as ms

        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_keep=2,
                min_messages=4,
                min_rewrite_savings_chars=0,
            )
            big_hist = [
                {"role": "user", "parts": [{"text": f"Step {i}: " + ("a" * 10_000)}]}
                for i in range(34)
            ]
            big_hist.append({"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"Path": "a.py"}}}]})
            big_hist.append({"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "ok"}}}]})
            with patch("frostbyte.mitm_summarizer.prefix_hashes", wraps=ms.prefix_hashes) as mock_ph:
                res = rw.apply(
                    big_hist,
                    auto_compact=True,
                    model="gemini-4-neon",
                    context_config_hash="cfg",
                    compact_min_messages=120,
                    compact_min_chars=500_000,
                )
            self.assertEqual(mock_ph.call_count, 1)
            self.assertTrue(res["fresh"])

    def test_summarize_segment_dedups_repeated_reads_writes_and_file_blocks(self) -> None:
        body_a = "\n".join(f"line_{i} = {i}  # padding content here" for i in range(18))
        body_b = "\n".join(f"other_{i} = {i}  # distinct range content" for i in range(18))
        seg = [
            {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "read_file", "args": {"Path": "src/app.py", "StartLine": 1, "EndLine": 18}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "read_file", "response": {"output": body_a}}}]},
            {"role": "model", "parts": [{"functionCall": {"id": "c2", "name": "read_file", "args": {"Path": "src/app.py", "StartLine": 19, "EndLine": 36}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c2", "name": "read_file", "response": {"output": body_b}}}]},
            {"role": "model", "parts": [{"functionCall": {"id": "c3", "name": "read_file", "args": {"Path": "src/app.py", "StartLine": 1, "EndLine": 18}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c3", "name": "read_file", "response": {"output": body_a}}}]},
            {"role": "model", "parts": [{"functionCall": {"id": "c4", "name": "edit_file", "args": {"Path": "src/other.py", "Target": "x", "Replacement": "y"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c4", "name": "edit_file", "response": {"output": "ok"}}}]},
            {"role": "user", "parts": [{"text": f"File: src/dup.py\n```python\n{body_a}\n```"}]},
            {"role": "user", "parts": [{"text": f"File: src/dup.py\n```python\n{body_a}\n```"}]},
        ]
        # Insert an earlier read of src/other.py before edit_file c4 to verify write invalidation
        seg.insert(0, {"role": "model", "parts": [{"functionCall": {"id": "c0", "name": "read_file", "args": {"Path": "src/other.py"}}}]})
        seg.insert(1, {"role": "user", "parts": [{"functionResponse": {"id": "c0", "name": "read_file", "response": {"output": body_b}}}]})

        out, raw_c, out_c = summarize_segment(seg)
        self.assertLess(out_c, raw_c)

        # c0 (src/other.py) superseded by edit_file c4
        r0 = out[1]["parts"][0]["functionResponse"]["response"]
        self.assertTrue(r0.get("frostbyte_mitm_dedup"))
        self.assertIn("other.py", r0["output"])

        # c1 (src/app.py 1-18) deduped by c3 (src/app.py 1-18)
        r1 = out[3]["parts"][0]["functionResponse"]["response"]
        self.assertTrue(r1.get("frostbyte_mitm_dedup"))
        self.assertIn("app.py", r1["output"])

        # c2 (src/app.py 19-36) has distinct range and was NOT written -> kept
        r2 = out[5]["parts"][0]["functionResponse"]["response"]
        self.assertFalse(r2.get("frostbyte_mitm_dedup", False))

        # c3 (latest read of src/app.py 1-18) kept (condensed or verbatim, not deduped)
        r3 = out[7]["parts"][0]["functionResponse"]["response"]
        self.assertFalse(r3.get("frostbyte_mitm_dedup", False))

        # Earlier File: src/dup.py block deduped, latest kept
        self.assertIn("[deduped/superseded: dup.py", out[10]["parts"][0]["text"])
        self.assertIn("File: src/dup.py", out[11]["parts"][0]["text"])

    def test_auto_compact_skips_tiny_delta_even_above_min_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
            )
            tiny_hist = []
            for i in range(15):
                tiny_hist.append({"role": "user", "parts": [{"text": f"hi {i}"}]})
                tiny_hist.append({"role": "model", "parts": [{"text": f"ok {i}"}]})
            tiny_hist.append({"role": "user", "parts": [{"text": "next"}]})
            res = rw.apply(
                tiny_hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg",
                compact_min_messages=20,
                compact_min_chars=160_000,
                compact_summary_budget=12_000,
            )
            self.assertFalse(res["compacted"])

    def test_auto_compact_keeps_recent_turns_verbatim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
            )
            hist = self._long_signed_history(4) + [{"role": "user", "parts": [{"text": "Follow-up on task 3"}]}]
            res = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg",
                compact_min_messages=10,
                compact_min_chars=5_000,
                compact_summary_budget=8_000,
                compact_keep_recent_turns=2,
            )
            self.assertTrue(res["compacted"])
            self.assertTrue(res["compact_fresh"])
            # 4 cycles (6 msgs each): cycles 0..1 compacted (boundary=12), cycles 2..3 + follow-up kept verbatim
            self.assertEqual(res["compact_boundary"], 12)
            out = res["contents"]
            self.assertEqual(len(out), 2 + (len(hist) - 12))
            self.assertEqual(out[2:], hist[12:])
            self.assertIn("User task 2", out[2]["parts"][0]["text"])
            self.assertIn("Task 3 verified", out[-2]["parts"][0]["text"])

    def test_deterministic_compactor_strips_ide_wrappers_and_keeps_conclusions(self) -> None:
        segment = [
            {
                "role": "user",
                "parts": [{
                    "text": (
                        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
                        "It is provided by the system.\n"
                        "<SYSTEM_MESSAGE>\n[Notice] Internal status\n</SYSTEM_MESSAGE>\n"
                        "<USER_REQUEST>\nTolong perbaiki parser compactor agar konteks tidak hilang\n</USER_REQUEST>\n"
                        "<ADDITIONAL_METADATA>\n"
                        "The current local time is: 2026-12-03T03:45:00+07:00.\n"
                        "The user's current state is as follows:\n"
                        "Active Document: d:\\repo\\NEW-IDEA.md (LANGUAGE_UNSPECIFIED)\n"
                        "Cursor is on line: 51\n"
                        "</ADDITIONAL_METADATA>"
                    )
                }],
            },
            {
                "role": "model",
                "parts": [
                    {"text": "Let me check mitm_summarizer.py first."},
                    {"functionCall": {"id": "c1", "name": "read_file", "args": {"Path": "src/mitm_summarizer.py"}}},
                ],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "c1", "name": "read_file", "response": {"output": "code"}}}],
            },
            {
                "role": "model",
                "parts": [{"text": "Root cause: wrapper metadata dominated select_key_lines(260) and cut user text."}],
            },
        ]
        pair, _ = build_compaction_pair(segment, budget=4_000)
        summary = pair[0]["parts"][0]["text"]
        self.assertIn("Tolong perbaiki parser compactor agar konteks tidak hilang", summary)
        self.assertNotIn("Active Document:", summary)
        self.assertNotIn("Cursor is on line:", summary)
        self.assertNotIn("<SYSTEM_MESSAGE>", summary)
        self.assertIn("Root cause: wrapper metadata dominated select_key_lines", summary)
        self.assertNotIn("Let me check mitm_summarizer.py first.", summary)

    def test_post_epoch_long_tool_loop_freezes_suffix_prefix_without_cache_churn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = FrozenPrefixStore(Path(tmp) / "frozen.json")
            cstore = FrozenPrefixStore(Path(tmp) / "compact.json")
            rw = PrefixRewriter(
                store=store,
                compact_store=cstore,
                min_messages=10,
                tail_keep=4,
                extend_min=8,
                extend_min_chars=24_000,
                extend_force_chars=50_000,
                min_rewrite_savings_chars=4_000,
            )

            # Establish Epoch 1 at boundary=6
            hist: list[dict] = []
            for t in range(3):
                hist.append({"role": "user", "parts": [{"text": f"Task {t}: " + ("ctx " * 400)}]})
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"c{t}", "name": "read_file", "args": {"Path": f"f{t}.py"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"c{t}", "name": "read_file", "response": {"output": f"body {t} " * 800}}}]})
                hist.append({"role": "model", "parts": [{"text": f"Done task {t}."}]})
            hist.append({"role": "user", "parts": [{"text": "Start big tool loop"}]})

            res1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=4,
                compact_min_chars=4_000,
                compact_summary_budget=1_200,
                compact_keep_recent_turns=1,
            )
            self.assertTrue(res1["compacted"])
            self.assertTrue(res1["compact_fresh"])
            cbnd = res1["compact_boundary"]
            self.assertGreater(cbnd, 0)

            # Now append a 16-turn tool loop (>80k suffix chars) with NO new user prompt
            for i in range(16):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"loop{i}", "name": "run_command", "args": {"CommandLine": f"cmd {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"loop{i}", "name": "run_command", "response": {"output": f"line {i} ok\n" * 600}}}]})

            res2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=80,
                compact_min_chars=160_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=2,
            )
            self.assertTrue(res2["compacted"])
            self.assertFalse(res2["compact_fresh"])
            self.assertTrue(res2["fresh"])
            self.assertEqual(res2["compact_boundary"], cbnd)
            self.assertGreater(res2["boundary"], cbnd)
            raw_total = sum(len(json.dumps(m)) for m in hist)
            out_total = sum(len(json.dumps(m)) for m in res2["contents"])
            self.assertLess(out_total, raw_total // 2)
            # Last tail_keep messages in suffix remain verbatim
            self.assertEqual(res2["contents"][-4:], hist[-4:])

            # Next tool step reuses the frozen suffix prefix byte-identically (cache stays hot)
            hist.append({"role": "model", "parts": [{"functionCall": {"id": "loop16", "name": "run_command", "args": {"CommandLine": "cmd 16"}}}]})
            hist.append({"role": "user", "parts": [{"functionResponse": {"id": "loop16", "name": "run_command", "response": {"output": "line 16 ok\n" * 100}}}]})
            res3 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=80,
                compact_min_chars=160_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=2,
            )
            self.assertTrue(res3["compacted"])
            self.assertFalse(res3["fresh"])
            self.assertFalse(res3["extended"])
            self.assertEqual(res3["boundary"], res2["boundary"])
            frozen_prefix_len = 2 + (res2["boundary"] - cbnd)
            self.assertEqual(res3["contents"][:frozen_prefix_len], res2["contents"][:frozen_prefix_len])

    def test_thought_signature_does_not_trigger_premature_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                tail_keep=2,
                min_messages=4,
                min_chars=1_000,
                extend_min=14,
                extend_min_chars=10_000,
                extend_force_chars=20_000,
                min_rewrite_savings_chars=2_000,
            )
            hist = fixed_history(4)
            r1 = rw.apply(hist)
            self.assertTrue(r1["fresh"])
            b1 = r1["boundary"]

            # Append 6 messages (< extend_min=14) with huge opaque thoughtSignatures (60k chars)
            # but tiny rewritable payloads (~1.5k chars < extend_force_chars=20k).
            sig = "S" * 20_000
            for i in range(3):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"c{i}", "name": "read_file", "args": {"Path": "a.py"}}, "thoughtSignature": sig}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"c{i}", "name": "read_file", "response": {"output": "ok\n" * 100}}}]})

            r2 = rw.apply(hist)
            self.assertFalse(r2["extended"])
            self.assertEqual(r2["boundary"], b1)

    def test_cache_breakeven_holds_large_frozen_prefix_against_small_savings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                tail_keep=2,
                min_messages=4,
                min_chars=1_000,
                extend_min=4,
                extend_min_chars=4_000,
                extend_force_chars=10_000,
                min_rewrite_savings_chars=4_000,
            )
            # Initial frozen prefix has large out_chars (~42k from immutable thoughtSignatures)
            sig = "T" * 20_000
            hist = [{"role": "user", "parts": [{"text": "Investigate"}]}]
            for i in range(3):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"b{i}", "name": "run_command", "args": {"CommandLine": "ls"}}, "thoughtSignature": sig}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"b{i}", "name": "run_command", "response": {"output": ("line ok\n" * 600)}}}]})
            r1 = rw.apply(hist)
            self.assertTrue(r1["fresh"])
            b1 = r1["boundary"]

            # Append >= extend_min messages saving ~6k chars (>= 4k flat, but < 35% of ~42k prev_out)
            for i in range(4):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"e{i}", "name": "run_command", "args": {"CommandLine": "pwd"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"e{i}", "name": "run_command", "response": {"output": ("small out\n" * 220)}}}]})
            r2 = rw.apply(hist)
            self.assertFalse(r2["extended"])
            self.assertEqual(r2["boundary"], b1)

    def test_post_epoch_suffix_defer_ignores_tail_and_thought_signatures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_keep=4,
                min_messages=8,
                min_chars=4_000,
                extend_min=10,
                extend_min_chars=20_000,
                extend_force_chars=50_000,
                min_rewrite_savings_chars=4_000,
            )
            hist: list[dict] = []
            for t in range(3):
                hist.append({"role": "user", "parts": [{"text": f"Task {t}: " + ("ctx " * 400)}]})
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"p{t}", "name": "read_file", "args": {"Path": f"f{t}.py"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"p{t}", "name": "read_file", "response": {"output": f"body {t} " * 800}}}]})
                hist.append({"role": "model", "parts": [{"text": f"Done task {t}."}]})
            hist.append({"role": "user", "parts": [{"text": "Start loop"}]})
            res1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=4,
                compact_min_chars=4_000,
                compact_summary_budget=1_200,
                compact_keep_recent_turns=1,
            )
            self.assertTrue(res1["compacted"])

            # Append 6 small messages (candidate suffix[:-4] ~3k) + 4 huge tail messages (80k total)
            for i in range(3):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"s{i}", "name": "run_command", "args": {"CommandLine": "echo ok"}}, "thoughtSignature": "X" * 10_000}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"s{i}", "name": "run_command", "response": {"output": "ok\n" * 50}}}]})
            for i in range(2):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"t{i}", "name": "read_file", "args": {"Path": "big.py"}}, "thoughtSignature": "Y" * 15_000}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"t{i}", "name": "read_file", "response": {"output": "big line\n" * 3_000}}}]})

            res2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=80,
                compact_min_chars=160_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(res2["compacted"])
            self.assertFalse(res2["fresh"])
            self.assertFalse(res2["extended"])

    def test_consecutive_user_messages_and_mid_loop_fallback_compact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
            )
            hist: list[dict] = []
            for t in range(3):
                hist.append({"role": "user", "parts": [{"text": f"Task {t}: " + ("ctx " * 400)}]})
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"u{t}", "name": "read_file", "args": {"Path": f"f{t}.py"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"u{t}", "name": "read_file", "response": {"output": f"body {t} " * 800}}}]})
                hist.append({"role": "model", "parts": [{"text": f"Done task {t}."}]})

            # Two consecutive user messages (user prompt + injected <SYSTEM_MESSAGE>)
            consec = hist + [
                {"role": "user", "parts": [{"text": "User request"}]},
                {"role": "user", "parts": [{"text": "<SYSTEM_MESSAGE>notice</SYSTEM_MESSAGE>"}]},
            ]
            r1 = rw.apply(
                consec,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=6,
                compact_min_chars=6_000,
                compact_summary_budget=1_200,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r1["compacted"])
            self.assertTrue(r1["compact_fresh"])
            self.assertEqual(r1["compact_boundary"], len(hist))
            self.assertEqual(len(r1["contents"]), 4)  # 2 compact pair + 2 trailing user msgs

            # Now simulate completing that turn + a huge next turn mid-tool-loop (> compact_min_messages)
            later = consec + [
                {"role": "model", "parts": [{"text": "Handled notice."}]},
            ]
            for t in range(3, 6):
                later.append({"role": "user", "parts": [{"text": f"Task {t}: " + ("ctx " * 400)}]})
                later.append({"role": "model", "parts": [{"functionCall": {"id": f"u{t}", "name": "read_file", "args": {"Path": f"g{t}.py"}}}]})
                later.append({"role": "user", "parts": [{"functionResponse": {"id": f"u{t}", "name": "read_file", "response": {"output": f"body {t} " * 800}}}]})
                later.append({"role": "model", "parts": [{"text": f"Done task {t}."}]})
            # Active user prompt + mid-tool-loop
            split_at = len(later)
            later += [
                {"role": "user", "parts": [{"text": "Active big task"}]},
                {"role": "model", "parts": [{"functionCall": {"id": "active1", "name": "run_command", "args": {"CommandLine": "ls"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "active1", "name": "run_command", "response": {"output": "ok"}}}]},
            ]
            r2 = rw.apply(
                later,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=8,
                compact_min_chars=12_000,
                compact_summary_budget=1_200,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r2["compacted"])
            self.assertTrue(r2["compact_extended"])
            self.assertEqual(r2["compact_boundary"], split_at)

    def test_cache_breakeven_requires_full_prev_out_savings_before_extending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                tail_keep=2,
                min_messages=6,
                min_chars=4_000,
                extend_min=4,
                extend_min_chars=4_000,
                extend_force_chars=10_000,
                min_rewrite_savings_chars=4_000,
            )
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Investigate"}]}]
            for i in range(4):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"c{i}", "name": "run_command", "args": {"CommandLine": f"cmd{i}"}}, "thoughtSignature": "S" * 10_000}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"c{i}", "name": "run_command", "response": {"output": f"out {i}\n" * 600}}}]})
            r1 = rw.apply(hist)
            self.assertTrue(r1["fresh"])
            b1 = r1["boundary"]

            # Append delta saving ~22k chars (~50% of ~42k prev_out, > old 0.35 threshold but < 1.0 * prev_out)
            for i in range(4, 9):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"c{i}", "name": "run_command", "args": {"CommandLine": f"cmd{i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"c{i}", "name": "run_command", "response": {"output": f"mid {i}\n" * 800}}}]})
            r2 = rw.apply(hist)
            self.assertFalse(r2["extended"])
            self.assertEqual(r2["boundary"], b1)

    def test_post_epoch_suffix_freezes_early_without_waiting_for_force_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_keep=4,
                min_messages=10,
                min_chars=10_000,
                extend_min=10,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = []
            for t in range(3):
                hist.append({"role": "user", "parts": [{"text": f"Task {t}: " + ("ctx " * 400)}]})
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"p{t}", "name": "read_file", "args": {"Path": f"f{t}.py"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"p{t}", "name": "read_file", "response": {"output": f"body {t} " * 800}}}]})
                hist.append({"role": "model", "parts": [{"text": f"Done task {t}."}]})
            hist.append({"role": "user", "parts": [{"text": "Start loop"}]})
            r1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=4,
                compact_min_chars=4_000,
                compact_summary_budget=1_200,
                compact_keep_recent_turns=1,
            )
            self.assertTrue(r1["compacted"])

            # Add ~65k rewritable chars in candidate_suffix (>= extend_min_chars=56k, << extend_force_chars=140k)
            for i in range(10):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"l{i}", "name": "run_command", "args": {"CommandLine": f"echo {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"l{i}", "name": "run_command", "response": {"output": f"line {i} ok\n" * 600}}}]})
            r2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=120,
                compact_min_chars=500_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r2["compacted"])
            self.assertTrue(r2["fresh"])
            self.assertFalse(r2["extended"])

    def test_post_epoch_suffix_skips_net_loss_cache_bust(self) -> None:
        from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter

        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=14_000,
                extend_min=20,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            hist = [
                {"role": "user", "parts": [{"text": "Initial task " + ("a" * 5000)}]},
                {"role": "model", "parts": [{"text": "Initial answer " + ("b" * 5000)}]},
                {"role": "user", "parts": [{"text": "Second task"}]},
            ]
            r1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=2,
                compact_min_chars=4_000,
                compact_summary_budget=1_200,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r1["compacted"])
            cb = r1["compact_boundary"]

            # Candidate suffix has ~60k rewritable savings, but immutable thoughtSignatures + large tail
            # push bust_out_chars > 140k so a fresh suffix rewrite cannot break even on Gemini cache.
            sig = "S" * 12_000
            for i in range(13):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"s{i}", "name": "run_command", "args": {"CommandLine": f"cmd {i}"}}, "thoughtSignature": sig}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"s{i}", "name": "run_command", "response": {"output": f"ok {i}\n" * 650}}}]})

            r2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=120,
                compact_min_chars=450_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r2["compacted"])
            self.assertFalse(r2["fresh"])
            self.assertFalse(r2["extended"])
            self.assertEqual(r2["boundary"], cb)

    def test_mid_loop_epoch_compaction_triggers_inside_single_huge_tool_loop(self) -> None:
        from frostbyte.mitm_summarizer import (
            FrozenPrefixStore,
            PrefixRewriter,
            build_llm_compaction_pair,
        )

        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=14_000,
                extend_min=20,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            hist = [{"role": "user", "parts": [{"text": "Investigate and fix all cache drops"}]}]
            for i in range(18):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"m{i}", "name": "read_file", "args": {"Path": f"f{i}.py"}}, "thoughtSignature": "T" * 4_000}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"m{i}", "name": "read_file", "response": {"output": f"data {i}\n" * 600}}}]})

            r1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=24,
                compact_min_chars=100_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r1["compacted"])
            self.assertTrue(r1["compact_fresh"])
            self.assertEqual(r1["compact_pair_len"], 1)
            self.assertEqual(r1["contents"][0]["role"], "user")
            self.assertEqual(r1["contents"][1]["role"], "model")
            for idx in range(1, len(r1["contents"])):
                self.assertNotEqual(r1["contents"][idx]["role"], r1["contents"][idx - 1]["role"])

            # Next tool step reuses the single-user compacted epoch byte-identically (cache stays hot)
            hist.append({"role": "model", "parts": [{"functionCall": {"id": "m14", "name": "read_file", "args": {"Path": "f14.py"}}}]})
            hist.append({"role": "user", "parts": [{"functionResponse": {"id": "m14", "name": "read_file", "response": {"output": "ok\n"}}}]})
            r2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=24,
                compact_min_chars=100_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r2["compacted"])
            self.assertFalse(r2["compact_fresh"])
            self.assertFalse(r2["fresh"])
            self.assertEqual(r2["contents"][:-2], r1["contents"])

            llm_pair, _ = build_llm_compaction_pair("Summary", hist[:10], budget=2_000, single_user_message=True)
            self.assertEqual(len(llm_pair), 1)
            self.assertEqual(llm_pair[0]["role"], "user")

    def test_drop_old_thoughts_strips_non_fc_signatures_but_keeps_fc_signatures(self) -> None:
        from frostbyte.mitm_summarizer import summarize_segment

        msgs = [
            {
                "role": "model",
                "parts": [
                    {"thought": True, "text": "thinking...", "thoughtSignature": "NONFC_SIG_1"},
                    {"text": "final text", "thoughtSignature": "NONFC_SIG_2"},
                    {"functionCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "ls"}}, "thoughtSignature": "FC_SIG_KEEP"},
                ],
            }
        ]
        out, _, _ = summarize_segment(msgs, drop_old_thoughts=True)
        parts = out[0]["parts"]
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0], {"text": "final text"})
        self.assertEqual(parts[1]["thoughtSignature"], "FC_SIG_KEEP")

    def test_mid_loop_epoch_compaction_works_with_cloudcode_model_role_responses(self) -> None:
        from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter, measure_contents_breakdown

        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=14_000,
                extend_min=20,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            # CloudCode / Antigravity sends functionResponse turns with role="model"
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Fix token leak across turns"}]}]
            for i in range(20):
                hist.append({
                    "role": "model",
                    "parts": [{"functionCall": {"id": f"cc{i}", "name": "read_file", "args": {"Path": f"f{i}.py"}}, "thoughtSignature": "T" * 4_000}],
                })
                hist.append({
                    "role": "model",
                    "parts": [{"functionResponse": {"id": f"cc{i}", "name": "read_file", "response": {"output": f"data {i}\n" * 600}}}],
                })

            r1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=24,
                compact_min_chars=140_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r1["compacted"])
            self.assertTrue(r1["compact_fresh"])
            self.assertEqual(r1["compact_pair_len"], 1)
            self.assertEqual(r1["contents"][0]["role"], "user")
            self.assertEqual(r1["contents"][1]["role"], "model")
            self.assertIn("functionCall", r1["contents"][1]["parts"][0])
            bd = measure_contents_breakdown(r1["contents"])
            self.assertLess(bd["thought_signature_count"], 10)

            # Next CloudCode tool turn reuses the compacted epoch byte-identically
            hist.append({
                "role": "model",
                "parts": [{"functionCall": {"id": "cc20", "name": "read_file", "args": {"Path": "f20.py"}}, "thoughtSignature": "T" * 4_000}],
            })
            hist.append({
                "role": "model",
                "parts": [{"functionResponse": {"id": "cc20", "name": "read_file", "response": {"output": "ok\n"}}}],
            })
            r2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=24,
                compact_min_chars=140_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r2["compacted"])
            self.assertFalse(r2["compact_fresh"])
            self.assertFalse(r2["compact_extended"])
            self.assertFalse(r2["fresh"])
            self.assertEqual(r2["contents"][:-2], r1["contents"])

            # Continue growing the same CloudCode loop until a 2nd mid-loop epoch compaction fires
            for i in range(21, 45):
                hist.append({
                    "role": "model",
                    "parts": [{"functionCall": {"id": f"cc{i}", "name": "read_file", "args": {"Path": f"f{i}.py"}}, "thoughtSignature": "T" * 4_000}],
                })
                hist.append({
                    "role": "model",
                    "parts": [{"functionResponse": {"id": f"cc{i}", "name": "read_file", "response": {"output": f"more {i}\n" * 600}}}],
                })
            r3 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=24,
                compact_min_chars=140_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r3["compacted"])
            self.assertTrue(r3["compact_extended"])
            self.assertGreater(r3["compact_boundary"], r1["compact_boundary"])
            self.assertEqual(r3["compact_pair_len"], 1)

    def test_mid_loop_epoch_compaction_requires_both_msgs_and_chars_or_runaway(self) -> None:
        from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter

        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=14_000,
                extend_min=20,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Many short steps"}]}]
            # 22 tool turns = 45 msgs; at idx=37 (~18 turns), ~80k chars (>= compact_min_messages=30, < compact_min_chars=200k)
            for i in range(22):
                hist.append({
                    "role": "model",
                    "parts": [{"functionCall": {"id": f"s{i}", "name": "run_command", "args": {"CommandLine": f"echo {i}"}}, "thoughtSignature": "S" * 1_500}],
                })
                hist.append({
                    "role": "model",
                    "parts": [{"functionResponse": {"id": f"s{i}", "name": "run_command", "response": {"output": f"out {i} detail\n" * 200}}}],
                })

            # AND gate: exceeding compact_min_messages alone without compact_min_chars must NOT compact prematurely
            res_blocked = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=30,
                compact_min_chars=200_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertFalse(res_blocked["compacted"])

            # Once BOTH delta_msgs >= compact_min_messages AND span_chars >= compact_min_chars hold, compaction triggers
            res_and = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg1",
                compact_min_messages=30,
                compact_min_chars=70_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(res_and["compacted"])
            self.assertTrue(res_and["compact_fresh"])
            self.assertGreaterEqual(res_and["compact_boundary"], 30)

            # Runaway safeguard: if span_chars >= max(compact_min_chars*2, 320_000), compacts even when delta_msgs < compact_min_messages
            huge_hist: list[dict] = [{"role": "user", "parts": [{"text": "Runaway payload"}]}]
            for i in range(10):
                huge_hist.append({
                    "role": "model",
                    "parts": [{"functionCall": {"id": f"r{i}", "name": "run_command", "args": {"CommandLine": f"cat big{i}"}}, "thoughtSignature": "R" * 4_000}],
                })
                huge_hist.append({
                    "role": "model",
                    "parts": [{"functionResponse": {"id": f"r{i}", "name": "run_command", "response": {"output": f"line {i} " + ("X" * 45_000)}}}],
                })
            res_runaway = rw.apply(
                huge_hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg2",
                compact_min_messages=100,
                compact_min_chars=140_000,
                compact_summary_budget=2_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(res_runaway["compacted"])
            self.assertTrue(res_runaway["compact_fresh"])

    def test_high_compact_threshold_defers_prefix_until_2x_headroom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_rewrite_savings_chars=16_000,
            )
            # 200k chars mid-tool-loop (5 turns = 11 msgs, < mid-loop msg threshold) with compact_min_chars=140k:
            # must defer up to 280k (2x) rather than capping at 160k (2 * DEFAULT_COMPACT_MIN_CHARS)
            # and busting cache right before the next user turn compacts.
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Investigate issue"}]}]
            for i in range(5):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"d{i}", "name": "run_command", "args": {"CommandLine": f"cmd {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"d{i}", "name": "run_command", "response": {"output": f"line {i} " * 5_500}}}]})

            res = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=28,
                compact_min_chars=140_000,
            )
            self.assertFalse(res["compacted"])
            self.assertTrue(res.get("skipped"))
            self.assertFalse(res["fresh"])

    def test_early_two_message_turn_does_not_defeat_auto_compact_defer_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=14_000,
                extend_min=20,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = [
                {"role": "user", "parts": [{"text": "Start\n" + ("context line\n" * 1_600)}]},
                {"role": "model", "parts": [{"text": "Initial analysis ok."}]},
            ]
            r2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=48,
                compact_min_chars=240_000,
                base_prefix_chars=30_000,
            )
            self.assertFalse(r2["compacted"])
            self.assertFalse(r2["fresh"])
            self.assertTrue(r2.get("skipped"))

            for i in range(15):
                hist.append({"role": "user", "parts": [{"text": f"Turn {i} prompt " + ("detail " * 800)}]})
                hist.append({"role": "model", "parts": [{"text": f"Turn {i} reply."}]})
            r_mid = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=48,
                compact_min_chars=240_000,
                base_prefix_chars=30_000,
            )
            self.assertFalse(r_mid["compacted"])
            self.assertFalse(r_mid["fresh"])
            self.assertFalse(r_mid["extended"])
            self.assertTrue(r_mid.get("skipped"))

    def test_post_epoch_suffix_defers_to_single_compaction_when_compact_min_lte_200k(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=14_000,
                extend_min=20,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Initial task"}]}]
            for i in range(16):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"e{i}", "name": "run_command", "args": {"CommandLine": f"step {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"e{i}", "name": "run_command", "response": {"output": f"epoch1 {i} " * 1_500}}}]})
            hist.append({"role": "model", "parts": [{"text": "Epoch 1 complete."}]})
            hist.append({"role": "user", "parts": [{"text": "Continue task"}]})
            r1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=28,
                compact_min_chars=140_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r1["compacted"])

            # Grow post-epoch suffix to ~85k chars (>= extend_min_chars=56k, < compact_min_chars=140k):
            # suffix prefix must NOT fire early and cause a double cache-bust before compaction.
            for i in range(8):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"p{i}", "name": "run_command", "args": {"CommandLine": f"post {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"p{i}", "name": "run_command", "response": {"output": f"post {i} detail\n" * 650}}}]})

            r2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=28,
                compact_min_chars=140_000,
                compact_keep_recent_turns=0,
            )
            self.assertFalse(r2["fresh"])
            self.assertFalse(r2["extended"])
            self.assertEqual(r2["compact_boundary"], r1["compact_boundary"])

            # Continue growing suffix past compact_min_chars=140k: compacts directly in ONE bust.
            for i in range(8, 20):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"p{i}", "name": "run_command", "args": {"CommandLine": f"post {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"p{i}", "name": "run_command", "response": {"output": f"post {i} detail\n" * 650}}}]})

            r3 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg1",
                compact_min_messages=28,
                compact_min_chars=140_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r3["compacted"])
            self.assertTrue(r3["compact_extended"])
            self.assertGreater(r3["compact_boundary"], r1["compact_boundary"])

    def test_high_compact_threshold_360k_defers_prefix_until_runaway_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter

            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=4,
                min_messages=10,
                min_chars=10_000,
                min_rewrite_savings_chars=16_000,
            )
            # ~380k chars mid-tool-loop (17 msgs >= min_messages=10, > 320k old cap, < 720k runaway_chars):
            # must defer instead of freezing a partial prefix at 320k.
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Investigate cache."}]}]
            for i in range(8):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"c{i}", "name": "run_command", "args": {"CommandLine": f"cmd {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"c{i}", "name": "run_command", "response": {"output": (f"line {i} ok\n" * 4_200)}}}]})
            res = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg360",
                compact_min_messages=64,
                compact_min_chars=360_000,
                compact_keep_recent_turns=6,
            )
            self.assertFalse(res["compacted"])
            self.assertFalse(res["fresh"])
            self.assertFalse(res["extended"])
            self.assertEqual(res["boundary"], 0)

    def test_post_epoch_suffix_defers_when_compact_min_chars_360k(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter

            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=4,
                min_messages=10,
                min_chars=10_000,
                extend_min=10,
                extend_min_chars=60_000,
                extend_force_chars=120_000,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Initial task"}]}]
            for i in range(16):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"e{i}", "name": "run_command", "args": {"CommandLine": f"step {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"e{i}", "name": "run_command", "response": {"output": f"epoch1 {i} " * 1_500}}}]})
            hist.append({"role": "model", "parts": [{"text": "Epoch 1 complete."}]})
            hist.append({"role": "user", "parts": [{"text": "Continue task"}]})
            r1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg360",
                compact_min_messages=10,
                compact_min_chars=40_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(r1["compacted"])

            # Grow post-epoch suffix to ~80k rewritable chars (>= 60k extend_min_chars, << 360k compact_min_chars):
            # must defer suffix freezing so cache is not busted mid-epoch.
            for i in range(10):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"p{i}", "name": "run_command", "args": {"CommandLine": f"post {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"p{i}", "name": "run_command", "response": {"output": f"post {i} detail\n" * 600}}}]})

            r2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg360",
                compact_min_messages=120,
                compact_min_chars=360_000,
                compact_keep_recent_turns=0,
            )
            self.assertFalse(r2["fresh"])
            self.assertFalse(r2["extended"])
            self.assertEqual(r2["compact_boundary"], r1["compact_boundary"])

    def test_idle_compact_triggers_below_360k_when_idle_exceeds_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter

            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=4,
                min_messages=10,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Start task"}]}]
            for i in range(14):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"i{i}", "name": "run_command", "args": {"CommandLine": f"cmd {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"i{i}", "name": "run_command", "response": {"output": f"out {i} detail\n" * 600}}}]})
            hist.append({"role": "model", "parts": [{"text": "Done."}]})
            hist.append({"role": "user", "parts": [{"text": "Continue after break"}]})

            res = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfgidle1",
                compact_min_messages=64,
                compact_min_chars=360_000,
                compact_keep_recent_turns=0,
                idle_seconds=665.0,
                idle_compact_ttl_sec=660.0,
                idle_compact_min_chars=80_000,
                idle_compact_min_messages=16,
            )
            self.assertTrue(res["compacted"])
            self.assertTrue(res["idle_compacted"])

    def test_idle_compact_does_not_trigger_when_idle_below_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter

            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=4,
                min_messages=10,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Start task"}]}]
            for i in range(14):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"i{i}", "name": "run_command", "args": {"CommandLine": f"cmd {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"i{i}", "name": "run_command", "response": {"output": f"out {i} detail\n" * 600}}}]})
            hist.append({"role": "model", "parts": [{"text": "Done."}]})
            hist.append({"role": "user", "parts": [{"text": "Continue soon"}]})

            res = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfgidle2",
                compact_min_messages=64,
                compact_min_chars=360_000,
                compact_keep_recent_turns=0,
                idle_seconds=300.0,
                idle_compact_ttl_sec=660.0,
                idle_compact_min_chars=80_000,
                idle_compact_min_messages=16,
            )
            self.assertFalse(res["compacted"])
            self.assertFalse(res.get("idle_compacted", False))

    def test_idle_compact_skips_tiny_session_below_idle_min_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter

            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=4,
                min_messages=10,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Start tiny"}]}]
            for i in range(6):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"t{i}", "name": "run_command", "args": {"CommandLine": f"echo {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"t{i}", "name": "run_command", "response": {"output": f"ok {i}"}}}]})
            hist.append({"role": "model", "parts": [{"text": "Done."}]})
            hist.append({"role": "user", "parts": [{"text": "Next"}]})

            res = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfgidle3",
                compact_min_messages=64,
                compact_min_chars=360_000,
                compact_keep_recent_turns=0,
                idle_seconds=900.0,
                idle_compact_ttl_sec=660.0,
                idle_compact_min_chars=80_000,
                idle_compact_min_messages=16,
            )
            self.assertFalse(res["compacted"])
            self.assertFalse(res.get("idle_compacted", False))


    def test_model_reply_presend_condense_is_cache_safe_across_turns_and_restarts(self) -> None:
        from frostbyte.mitm_summarizer import (
            FrozenPrefixStore,
            MODEL_CONDENSE_MARKER,
            ModelSummaryStore,
            PrefixRewriter,
            find_condensable_model_parts,
        )

        long_reply = "\n".join(
            f"- Step {i}: inspected src/frostbyte/mitm_summarizer.py and verified cache invariant #{i}."
            for i in range(60)
        )
        self.assertGreater(len(long_reply), 4_000)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            calls: list[tuple[str, int, str]] = []

            def fake_llm(text: str, budget: int, prev_user: str) -> str:
                calls.append((text, budget, prev_user))
                return "Condensed summary: inspected mitm_summarizer.py, cache invariant verified across 60 steps."

            store_path = tmp_path / "model_summaries.json"
            rw1 = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=50_000,
                model_condense_min_chars=2_000,
                model_condense_budget=600,
                model_summary_store=ModelSummaryStore(store_path),
                model_condense_fn=fake_llm,
            )

            # Turn 2: [U0, M0 (frontier), U1] -> M0 condensed once and persisted
            hist = [
                {"role": "user", "parts": [{"text": "Explain mitm_summarizer invariants"}]},
                {
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": "internal thought should stay"},
                        {"text": long_reply, "thoughtSignature": "TEXT_SIG_STRIP"},
                        {"functionCall": {"id": "fc1", "name": "read_file", "args": {"Path": "a.py"}}, "thoughtSignature": "FC_SIG_KEEP"},
                    ],
                },
                {"role": "user", "parts": [{"text": "Great, what next?"}]},
            ]
            cands = find_condensable_model_parts(hist, min_chars=2_000, budget=600)
            self.assertEqual(len(cands), 1)
            self.assertIn("Explain mitm_summarizer invariants", cands[0]["prev_user_text"])

            res1 = rw1.apply(hist)
            self.assertTrue(res1.get("tail_rewritten"))
            self.assertEqual(len(calls), 1)
            m0_parts = res1["contents"][1]["parts"]
            self.assertEqual(m0_parts[0], {"thought": True, "text": "internal thought should stay"})
            self.assertIn(MODEL_CONDENSE_MARKER, m0_parts[1]["text"])
            self.assertNotIn("thoughtSignature", m0_parts[1])
            self.assertEqual(m0_parts[2]["thoughtSignature"], "FC_SIG_KEEP")
            frozen_m0_text = m0_parts[1]["text"]

            # Turn 3 after proxy restart: new PrefixRewriter loads persisted ModelSummaryStore
            # and a different fake_llm must NOT be called for M0; bytes stay 100% identical.
            def different_llm(_t: str, _b: int, _u: str) -> str:
                raise AssertionError("Must not re-summarize cached prior model reply!")

            rw2 = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=50_000,
                model_condense_min_chars=2_000,
                model_condense_budget=600,
                model_summary_store=ModelSummaryStore(store_path),
                model_condense_fn=different_llm,
            )
            hist.extend([
                {"role": "model", "parts": [{"text": "Short follow-up answer."}]},
                {"role": "user", "parts": [{"text": "Any caveats?"}]},
            ])
            res2 = rw2.apply(hist)
            self.assertEqual(res2["contents"][1]["parts"][1]["text"], frozen_m0_text)

    def test_model_reply_presend_never_retroactively_rewrites_already_sent_messages(self) -> None:
        from frostbyte.mitm_summarizer import FrozenPrefixStore, ModelSummaryStore, PrefixRewriter

        old_long = "Old already-cached reply line.\n" * 180
        new_long = "New frontier reply line.\n" * 180
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=80_000,
                model_condense_min_chars=2_000,
                model_condense_budget=600,
                model_summary_store=ModelSummaryStore(tmp_path / "model_summaries.json"),
            )
            hist = [
                {"role": "user", "parts": [{"text": "Turn 1"}]},
                {"role": "model", "parts": [{"text": old_long}]},  # idx=1 (< len-2=3): already sent!
                {"role": "user", "parts": [{"text": "Turn 2"}]},
                {"role": "model", "parts": [{"text": new_long}]},  # idx=3 (== len-2): frontier!
                {"role": "user", "parts": [{"text": "Turn 3"}]},
            ]
            res = rw.apply(hist)
            # idx=1 must remain verbatim so server prefix cache is never busted retroactively
            self.assertEqual(res["contents"][1]["parts"][0]["text"], old_long)
            # idx=3 (frontier) is condensed deterministically
            self.assertLess(len(res["contents"][3]["parts"][0]["text"]), len(new_long) // 2)

    def test_model_reply_presend_falls_back_to_deterministic_on_llm_error(self) -> None:
        from frostbyte.mitm_summarizer import (
            FrozenPrefixStore,
            MODEL_CONDENSE_MARKER,
            ModelSummaryStore,
            PrefixRewriter,
        )

        long_reply = "\n".join(
            f"Check {i}: file src/frostbyte/dashboard.py line {i * 10} handled metric #{i}."
            for i in range(90)
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            def broken_llm(_t: str, _b: int, _u: str) -> str:
                raise RuntimeError("upstream timeout")

            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=80_000,
                model_condense_min_chars=2_000,
                model_condense_budget=700,
                model_summary_store=ModelSummaryStore(tmp_path / "model_summaries.json"),
                model_condense_fn=broken_llm,
            )
            hist = [
                {"role": "user", "parts": [{"text": "Analyze dashboard"}]},
                {"role": "model", "parts": [{"text": long_reply}]},
                {"role": "user", "parts": [{"text": "Next?"}]},
            ]
            res = rw.apply(hist)
            condensed = res["contents"][1]["parts"][0]["text"]
            self.assertIn(MODEL_CONDENSE_MARKER, condensed)
            self.assertLess(len(condensed), 1_000)

    def test_subagent_single_message_intra_compaction_and_prefix_stability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                compact_store=FrozenPrefixStore(tmp_path / "compact.json"),
                min_messages=20,
                min_chars=24_000,
            )
            parts: list[dict] = [{"text": "Investigate module X and run checks."}]
            for i in range(14):
                parts.append(
                    {
                        "functionCall": {
                            "id": f"c_{i}",
                            "name": "run_command",
                            "args": {"CommandLine": f"pytest tests/mod_{i}.py"},
                        }
                    }
                )
                parts.append(
                    {
                        "functionResponse": {
                            "id": f"c_{i}",
                            "name": "run_command",
                            "response": {"output": "\n".join(f"log {i}-{j} " + "x" * 90 for j in range(35))},
                        }
                    }
                )
            contents1 = [{"role": "user", "parts": parts}]
            r1 = rw.apply(
                contents1,
                auto_compact=True,
                model="gemini-4",
                compact_min_messages=24,
                compact_min_chars=30_000,
                compact_summary_budget=4_000,
                compact_keep_recent_turns=2,
            )
            self.assertTrue(r1["compacted"])
            self.assertTrue(r1["compact_intra_message"])
            out_parts1 = r1["contents"][0]["parts"]
            self.assertLess(len(out_parts1), len(parts))
            self.assertIn("FROSTBYTE_AUTO_COMPACT", out_parts1[0]["text"])
            # Latest functionResponse stays verbatim in tail
            self.assertEqual(out_parts1[-1], parts[-1])

            # Adding 1 more call/response pair hits frozen intra-message epoch (byte-identical summary part)
            parts2 = list(parts) + [
                {"functionCall": {"id": "c_14", "name": "run_command", "args": {"CommandLine": "pytest -q"}}},
                {"functionResponse": {"id": "c_14", "name": "run_command", "response": {"output": "15 passed"}}},
            ]
            r2 = rw.apply(
                [{"role": "user", "parts": parts2}],
                auto_compact=True,
                model="gemini-4",
                compact_min_messages=24,
                compact_min_chars=30_000,
                compact_summary_budget=4_000,
                compact_keep_recent_turns=2,
            )
            self.assertTrue(r2["compacted"])
            self.assertTrue(r2["compact_hit"])
            self.assertEqual(r2["contents"][0]["parts"][0], out_parts1[0])

    def test_subagent_two_messages_tail_read_dedup_and_presend_condense(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=20,
                min_chars=120_000,
                presend_condense_min_chars=3_000,
                tail_read_dedup=True,
            )
            file_body = "\n".join(f"def fn_{i}(): return {i}  # padding text" for i in range(40))
            noisy_log = "\n".join(f"[INFO] step {i} ok " + "z" * 80 for i in range(80))
            latest_log = "\n".join(f"[LIVE] latest {i} " + "w" * 80 for i in range(80))
            contents = [
                {"role": "user", "parts": [{"text": "Subagent task"}]},
                {
                    "role": "user",
                    "parts": [
                        {"functionCall": {"id": "r1", "name": "read_file", "args": {"Path": "src/a.py"}}},
                        {"functionResponse": {"id": "r1", "name": "read_file", "response": {"output": file_body}}},
                        {"functionCall": {"id": "cmd1", "name": "run_command", "args": {"CommandLine": "pytest"}}},
                        {"functionResponse": {"id": "cmd1", "name": "run_command", "response": {"output": noisy_log}}},
                        {"functionCall": {"id": "r2", "name": "read_file", "args": {"Path": "src/a.py"}}},
                        {"functionResponse": {"id": "r2", "name": "read_file", "response": {"output": file_body}}},
                        {"functionCall": {"id": "cmd2", "name": "run_command", "args": {"CommandLine": "pytest -k last"}}},
                        {"functionResponse": {"id": "cmd2", "name": "run_command", "response": {"output": latest_log}}},
                    ],
                },
            ]
            res = rw.apply(contents)
            self.assertTrue(res.get("tail_rewritten"))
            out_parts = res["contents"][1]["parts"]
            # First read remains verbatim
            self.assertEqual(out_parts[1]["functionResponse"]["response"]["output"], file_body)
            # Older noisy run_command got presend-condensed
            self.assertLess(len(out_parts[3]["functionResponse"]["response"]["output"]), len(noisy_log))
            # Duplicate read_file got deduped
            self.assertIn("[deduped:", out_parts[5]["functionResponse"]["response"]["output"])
            # Latest functionResponse stays raw/protected
            self.assertEqual(out_parts[7]["functionResponse"]["response"]["output"], latest_log)

    def test_drop_old_thoughts_strips_prior_thoughts_and_preserves_fc_signatures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw_on = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix_on.json"),
                min_messages=20,
                min_chars=120_000,
                drop_old_thoughts=True,
                presend_condense_min_chars=0,
                tail_read_dedup=False,
            )
            rw_off = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix_off.json"),
                min_messages=20,
                min_chars=120_000,
                drop_old_thoughts=False,
                presend_condense_min_chars=0,
                tail_read_dedup=False,
            )
            old_thought = "Internal reasoning " + "t" * 400
            old_sig = "SIG_OLD_" + "s" * 400
            fc_sig = "SIG_FC_" + "f" * 400
            latest_thought = "Latest turn reasoning " + "l" * 400
            contents = [
                {"role": "user", "parts": [{"text": "Step 1"}]},
                {
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": old_thought},
                        {"text": "Working on it", "thoughtSignature": old_sig},
                        {"functionCall": {"name": "read_file", "args": {"Path": "a.py"}}, "thoughtSignature": fc_sig},
                    ],
                },
                {"role": "user", "parts": [{"text": "Step 2"}]},
                {
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": latest_thought},
                        {"text": "Done"},
                    ],
                },
            ]

            res_off = rw_off.apply(contents)
            self.assertTrue(res_off["skipped"])
            self.assertFalse(res_off.get("thoughts_dropped"))
            self.assertEqual(res_off["contents"], contents)

            res_on = rw_on.apply(contents)
            self.assertTrue(res_on["thoughts_dropped"])
            self.assertGreater(res_on["thoughts_dropped_chars"], 700)
            self.assertTrue(res_on["tail_rewritten"])

            old_model_parts = res_on["contents"][1]["parts"]
            self.assertEqual(len(old_model_parts), 2)
            self.assertEqual(old_model_parts[0], {"text": "Working on it"})
            self.assertEqual(old_model_parts[1]["thoughtSignature"], fc_sig)
            # Latest turn remains completely untouched
            self.assertEqual(res_on["contents"][3], contents[3])

    def test_drop_old_thoughts_does_not_retroactively_mutate_deep_history_on_cache_miss(self) -> None:
        """Regression for msg[4]_thoughts_dropped (1.16M uncached tok): when _tail_frozen
        misses an old entry in a long session (e.g. LRU eviction or restart), drop_old_thoughts
        must NOT retroactively mutate historical messages like msg[4], only the newly arrived tail.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=96,
                min_chars=420_000,
                drop_old_thoughts=True,
                presend_condense_min_chars=0,
                tail_read_dedup=False,
                model_condense_min_chars=0,
            )
            contents: list[dict] = []
            for i in range(10):
                contents.append({"role": "user", "parts": [{"text": f"user turn {i}"}]})
                contents.append({
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": f"historical thought {i} " * 30},
                        {"text": f"model reply {i}"},
                    ],
                })
            res = rw.apply(contents, session_key="sess-deep")
            self.assertEqual(res["contents"][3], contents[3])
            self.assertEqual(res["contents"][5], contents[5])
            self.assertEqual(len(res["contents"][17]["parts"]), 1)
            self.assertEqual(res["contents"][17]["parts"][0], {"text": "model reply 8"})
            self.assertEqual(res["contents"][19], contents[19])

    def test_tail_read_dedup_handles_index_zero_first_read_with_subsequent_range(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=20,
                min_chars=240_000,
                presend_condense_min_chars=0,
                tail_read_dedup=True,
                model_condense_min_chars=0,
            )
            full_body = "\n".join(f"line_{i} = {i}  # padding content here" for i in range(40))
            slice_body = "\n".join(f"line_{i} = {i}  # padding content here" for i in range(15))
            contents = [
                {
                    "role": "user",
                    "parts": [
                        {"functionCall": {"id": "r0", "name": "read_file", "args": {"Path": "src/a.py"}}},
                        {"functionResponse": {"id": "r0", "name": "read_file", "response": {"output": full_body}}},
                    ],
                },
                {"role": "model", "parts": [{"text": "Checked full file."}]},
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "r1",
                                "name": "read_file",
                                "args": {"Path": "src/a.py", "StartLine": 1, "EndLine": 15},
                            }
                        },
                        {"functionResponse": {"id": "r1", "name": "read_file", "response": {"output": slice_body}}},
                    ],
                },
            ]
            res = rw.apply(contents)
            self.assertTrue(res.get("tail_rewritten"))
            self.assertEqual(res["contents"][0]["parts"][1]["functionResponse"]["response"]["output"], full_body)
            dedup_out = res["contents"][2]["parts"][1]["functionResponse"]["response"]["output"]
            self.assertIn("[deduped:", dedup_out)
            self.assertIn("msg #1", dedup_out)

    def test_presend_condense_preserves_curated_frostbyte_commands_and_condenses_exec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=20,
                min_chars=240_000,
                presend_condense_min_chars=1_200,
                tail_read_dedup=False,
                model_condense_min_chars=0,
            )
            slice_out = "\n".join(f"{i:03d}: def fn_{i}(): return {i}  # curated slice" for i in range(45))
            noisy_out = "\n".join(f"[INFO] test item {i} ok " + "x" * 70 for i in range(45))
            contents = [
                {"role": "user", "parts": [{"text": "Inspect and test"}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "c_read",
                                "name": "run_command",
                                "args": {"CommandLine": 'frostbyte read "src/a.py" --start 1 --end 45'},
                            }
                        }
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": "c_read", "name": "run_command", "response": {"output": slice_out}}}
                    ],
                },
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "c_byp",
                                "name": "run_command",
                                "args": {"CommandLine": '& "C:\\Python311\\python.exe" -m frostbyte bypass --b64 ZHVtbXk='},
                            }
                        }
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": "c_byp", "name": "run_command", "response": {"output": slice_out}}}
                    ],
                },
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "c_exec",
                                "name": "run_command",
                                "args": {"CommandLine": "frostbyte exec --b64 ZHVtbXk="},
                            }
                        }
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": "c_exec", "name": "run_command", "response": {"output": noisy_out}}}
                    ],
                },
            ]
            res = rw.apply(contents)
            self.assertEqual(res["contents"][2]["parts"][0]["functionResponse"]["response"]["output"], slice_out)
            self.assertEqual(res["contents"][4]["parts"][0]["functionResponse"]["response"]["output"], slice_out)
            self.assertLess(
                len(res["contents"][6]["parts"][0]["functionResponse"]["response"]["output"]),
                len(noisy_out) // 2,
            )

            # Two-message subagent path also protects curated frostbyte commands
            sub_contents = [
                {"role": "user", "parts": [{"text": "Subagent inspect"}]},
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "s_read",
                                "name": "run_command",
                                "args": {"CommandLine": "frostbyte map"},
                            }
                        },
                        {"functionResponse": {"id": "s_read", "name": "run_command", "response": {"output": slice_out}}},
                        {
                            "functionCall": {
                                "id": "s_exec",
                                "name": "run_command",
                                "args": {"CommandLine": "frostbyte exec --b64 ZHVtbXk="},
                            }
                        },
                        {"functionResponse": {"id": "s_exec", "name": "run_command", "response": {"output": noisy_out}}},
                        {
                            "functionCall": {
                                "id": "s_last",
                                "name": "run_command",
                                "args": {"CommandLine": "pytest -q"},
                            }
                        },
                        {"functionResponse": {"id": "s_last", "name": "run_command", "response": {"output": noisy_out}}},
                    ],
                },
            ]
            sub_res = rw.apply(sub_contents)
            sub_parts = sub_res["contents"][1]["parts"]
            self.assertEqual(sub_parts[1]["functionResponse"]["response"]["output"], slice_out)
            self.assertLess(len(sub_parts[3]["functionResponse"]["response"]["output"]), len(noisy_out) // 2)
            self.assertEqual(sub_parts[5]["functionResponse"]["response"]["output"], noisy_out)

    def test_model_summary_store_retains_more_than_256_entries(self) -> None:
        from frostbyte.mitm_summarizer import ModelSummaryStore

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model_summaries.json"
            store = ModelSummaryStore(path)
            self.assertGreaterEqual(store.max_entries, 2048)
            for i in range(300):
                store.put(f"key_{i}", f"summary_{i}")
            reloaded = ModelSummaryStore(path)
            self.assertEqual(reloaded.get("key_0"), "summary_0")
            self.assertEqual(reloaded.get("key_299"), "summary_299")

    def test_presend_condense_covers_command_status_read_url_and_ctx_execute_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=20,
                min_chars=240_000,
                presend_condense_min_chars=1_200,
                tail_read_dedup=False,
                model_condense_min_chars=0,
            )
            noisy_out = "\n".join(f"[INFO] log line {i} ok " + "x" * 70 for i in range(45))
            curated_slice = "\n".join(f"{i:03d}: def fn_{i}(): return {i}  # curated" for i in range(45))
            contents = [
                {"role": "user", "parts": [{"text": "Run tools"}]},
                {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"id": "m_cs", "name": "command_status", "args": {"CommandId": "cmd1"}}},
                        {"functionCall": {"id": "m_url", "name": "read_url_content", "args": {"Url": "https://example.com"}}},
                        {"functionCall": {"id": "m_ctx", "name": "call_mcp_tool", "args": {"ServerName": "context-mode", "ToolName": "ctx_execute", "Arguments": {"code": "ls"}}}},
                        {"functionCall": {"id": "m_sqz", "name": "call_mcp_tool", "args": {"ServerName": "sqz", "ToolName": "sqz_read_file", "Arguments": {"path": "a.py"}}}},
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": "m_cs", "name": "command_status", "response": {"output": noisy_out}}},
                        {"functionResponse": {"id": "m_url", "name": "read_url_content", "response": {"output": noisy_out}}},
                        {"functionResponse": {"id": "m_ctx", "name": "call_mcp_tool", "response": {"output": noisy_out}}},
                        {"functionResponse": {"id": "m_sqz", "name": "call_mcp_tool", "response": {"output": curated_slice}}},
                    ],
                },
            ]
            res = rw.apply(contents)
            parts = res["contents"][2]["parts"]
            self.assertLess(len(parts[0]["functionResponse"]["response"]["output"]), len(noisy_out) // 2)
            self.assertLess(len(parts[1]["functionResponse"]["response"]["output"]), len(noisy_out) // 2)
            self.assertLess(len(parts[2]["functionResponse"]["response"]["output"]), len(noisy_out) // 2)
            self.assertEqual(parts[3]["functionResponse"]["response"]["output"], curated_slice)

    def test_tail_read_dedup_covers_call_mcp_tool_sqz_read_and_get_code_snippet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=20,
                min_chars=240_000,
                presend_condense_min_chars=0,
                tail_read_dedup=True,
                model_condense_min_chars=0,
            )
            file_body = "\n".join(f"{i:03d}: line of code {i} " + "x" * 30 for i in range(25))
            contents = [
                {"role": "user", "parts": [{"text": "Read twice via MCP"}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "mcp_r1",
                                "name": "call_mcp_tool",
                                "args": {"ServerName": "sqz", "ToolName": "sqz_read_file", "Arguments": {"path": "d:/repo/a.py", "offset": 1, "limit": 25}},
                            }
                        },
                        {
                            "functionCall": {
                                "id": "mcp_g1",
                                "name": "call_mcp_tool",
                                "args": {"ServerName": "codebase-memory-mcp", "ToolName": "get_code_snippet", "Arguments": {"file_path": "d:/repo/b.py", "start_line": 10, "end_line": 30}},
                            }
                        },
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": "mcp_r1", "name": "call_mcp_tool", "response": {"output": file_body}}},
                        {"functionResponse": {"id": "mcp_g1", "name": "call_mcp_tool", "response": {"output": file_body}}},
                    ],
                },
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "mcp_r2",
                                "name": "call_mcp_tool",
                                "args": {"ServerName": "sqz", "ToolName": "sqz_read_file", "Arguments": {"path": "d:/repo/a.py", "offset": 1, "limit": 25}},
                            }
                        },
                        {
                            "functionCall": {
                                "id": "mcp_g2",
                                "name": "call_mcp_tool",
                                "args": {"ServerName": "codebase-memory-mcp", "ToolName": "get_code_snippet", "Arguments": {"file_path": "d:/repo/b.py", "start_line": 10, "end_line": 30}},
                            }
                        },
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": "mcp_r2", "name": "call_mcp_tool", "response": {"output": file_body}}},
                        {"functionResponse": {"id": "mcp_g2", "name": "call_mcp_tool", "response": {"output": file_body}}},
                    ],
                },
            ]
            res = rw.apply(contents)
            out_parts = res["contents"][4]["parts"]
            self.assertIn("[deduped:", out_parts[0]["functionResponse"]["response"]["output"])
            self.assertIn("[deduped:", out_parts[1]["functionResponse"]["response"]["output"])

    def test_model_summary_store_rejects_stale_corrupted_fragments(self) -> None:
        from frostbyte.mitm_summarizer import ModelSummaryStore

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "model_summaries.json"
            p.write_text(
                json.dumps({
                    "bad1": "[frostbyte condensed prior reply: 5623->121 chars]\nL2130) ([L2579](file:///d:/x.py#L2579",
                    "good1": "[frostbyte condensed prior reply: 5623->80 chars]\nAll 176 tests passed cleanly.",
                }),
                encoding="utf-8",
            )
            store = ModelSummaryStore(p)
            self.assertIsNone(store.get("bad1"))
            self.assertIsNotNone(store.get("good1"))

    def test_presend_condense_includes_mcp_search_and_graph_but_skips_code_reads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=20,
                min_chars=240_000,
                presend_condense_min_chars=1200,
                tail_read_dedup=False,
                model_condense_min_chars=0,
            )
            big_grep = "\n".join(f"match_{i}: src/mod_{i}.py:10: def foo_{i}(): pass" + "x" * 20 for i in range(60))
            big_read = "\n".join(f"{i:03d}: code_line_{i} = {i} " + "y" * 20 for i in range(60))
            contents = [
                {"role": "user", "parts": [{"text": "Search and read"}]},
                {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"id": "m1", "name": "call_mcp_tool", "args": {"ServerName": "sqz", "ToolName": "sqz_grep", "Arguments": {"pattern": "foo"}}}},
                        {"functionCall": {"id": "m2", "name": "call_mcp_tool", "args": {"ServerName": "codebase-memory-mcp", "ToolName": "search_graph", "Arguments": {"query": "bar"}}}},
                        {"functionCall": {"id": "m3", "name": "call_mcp_tool", "args": {"ServerName": "sqz", "ToolName": "sqz_read_file", "Arguments": {"path": "a.py"}}}},
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": "m1", "name": "call_mcp_tool", "response": {"output": big_grep}}},
                        {"functionResponse": {"id": "m2", "name": "call_mcp_tool", "response": {"output": big_grep}}},
                        {"functionResponse": {"id": "m3", "name": "call_mcp_tool", "response": {"output": big_read}}},
                    ],
                },
            ]
            res = rw.apply(contents)
            out_parts = res["contents"][2]["parts"]
            self.assertTrue(out_parts[0]["functionResponse"]["response"].get("frostbyte_mitm_summary"))
            self.assertTrue(out_parts[1]["functionResponse"]["response"].get("frostbyte_mitm_summary"))
            self.assertEqual(out_parts[2]["functionResponse"]["response"]["output"], big_read)

    def test_epoch_compaction_advances_when_keep_recent_turns_lands_at_or_before_prev_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                compact_store=FrozenPrefixStore(tmp_path / "epochs.json"),
                tail_keep=4,
                min_messages=10,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = []
            # Build 8 initial user Q&A turns -> epoch 1 compacts before the last 6 turns
            for i in range(8):
                hist.append({"role": "user", "parts": [{"text": f"Init Q{i}: " + "x" * 12_000}]})
                hist.append({"role": "model", "parts": [{"text": f"Init A{i}: ok"}]})
            hist.append({"role": "user", "parts": [{"text": "Start phase 2"}]})

            res1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_adv1",
                compact_min_messages=4,
                compact_min_chars=20_000,
                compact_keep_recent_turns=0,
            )
            self.assertTrue(res1["compacted"])
            ep1_boundary = int(res1["compact_boundary"])
            self.assertGreater(ep1_boundary, 0)

            # Now simulate 1 heavy tool loop (< 6 user turns since ep1_boundary) + fresh user turn
            hist.append({"role": "model", "parts": [{"text": "Working on phase 2."}]})
            hist.append({"role": "user", "parts": [{"text": "Continue heavy tool work"}]})
            for j in range(14):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"c{j}", "name": "run_command", "args": {"CommandLine": f"cmd {j}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"c{j}", "name": "run_command", "response": {"output": f"out {j}\n" * 1100}}}]})
            hist.append({"role": "model", "parts": [{"text": "Done heavy work."}]})
            hist.append({"role": "user", "parts": [{"text": "sudah saya restart. coba pantau"}]})
            hist.append({"role": "user", "parts": [{"text": "<SYSTEM_MESSAGE>server restarted</SYSTEM_MESSAGE>"}]})

            from frostbyte.epoch_compactor import _find_compaction_target

            self.assertLessEqual(_find_compaction_target(hist, 6), ep1_boundary)

            res2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_adv1",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=6,
                idle_seconds=5244.0,
                idle_compact_ttl_sec=660.0,
                idle_compact_min_chars=80_000,
                idle_compact_min_messages=16,
                restart_compact=True,
            )
            self.assertTrue(res2["compacted"])
            self.assertTrue(res2["compact_extended"])
            self.assertTrue(res2["idle_compacted"])
            self.assertGreater(int(res2["compact_boundary"]), ep1_boundary)

    def test_idle_compacted_is_false_when_reusing_old_epoch_without_new_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                compact_store=FrozenPrefixStore(tmp_path / "epochs.json"),
                tail_keep=4,
                min_messages=10,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Start task"}]}]
            for i in range(14):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"i{i}", "name": "run_command", "args": {"CommandLine": f"cmd {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"i{i}", "name": "run_command", "response": {"output": f"out {i} detail\n" * 600}}}]})
            hist.append({"role": "model", "parts": [{"text": "Done."}]})
            hist.append({"role": "user", "parts": [{"text": "First prompt"}]})

            res1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_idle_reuse",
                compact_min_messages=64,
                compact_min_chars=360_000,
                compact_keep_recent_turns=0,
                idle_seconds=700.0,
                idle_compact_ttl_sec=660.0,
                idle_compact_min_chars=80_000,
                idle_compact_min_messages=16,
            )
            self.assertTrue(res1["compact_fresh"])
            self.assertTrue(res1["idle_compacted"])

            # Small follow-up after another long idle: reuses old epoch, must NOT claim idle_compacted
            hist.append({"role": "model", "parts": [{"text": "Short reply"}]})
            hist.append({"role": "user", "parts": [{"text": "Short follow-up"}]})
            res2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_idle_reuse",
                compact_min_messages=64,
                compact_min_chars=360_000,
                compact_keep_recent_turns=0,
                idle_seconds=900.0,
                idle_compact_ttl_sec=660.0,
                idle_compact_min_chars=80_000,
                idle_compact_min_messages=16,
            )
            self.assertTrue(res2["compacted"])
            self.assertFalse(res2["compact_fresh"])
            self.assertFalse(res2["compact_extended"])
            self.assertFalse(res2["idle_compacted"])
            self.assertFalse(res2["restart_compacted"])

    def test_runaway_total_tail_compacts_directly_without_prefix_cache_churn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=14_000,
                extend_min=20,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            # 38 messages total (< compact_min_messages=48), > 480k total chars (>= runaway_chars),
            # with ~380k in 0..30 (>= compact_min_chars=240k, < runaway_chars=480k) and ~120k in 30..38.
            # Must compact directly in one shot rather than freezing a partial prefix via _apply_prefix.
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Start audit"}]}]
            for i in range(14):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"a{i}", "name": "run_command", "args": {"CommandLine": f"cmd {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"a{i}", "name": "run_command", "response": {"output": (f"log {i} " * 4_300)}}}]})
            hist.append({"role": "model", "parts": [{"text": "Intermediate summary."}]})
            hist.append({"role": "user", "parts": [{"text": "Keep auditing"}]})
            for i in range(4):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"b{i}", "name": "run_command", "args": {"CommandLine": f"tail {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"b{i}", "name": "run_command", "response": {"output": (f"tail {i} " * 4_800)}}}]})

            res1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_runaway_direct",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(res1["compacted"])
            self.assertTrue(res1["compact_fresh"])
            self.assertEqual(res1["compact_boundary"], 30)

            # Follow-up turns reuse the compacted epoch with zero further cache busts
            hist.append({"role": "model", "parts": [{"functionCall": {"id": "c0", "name": "run_command", "args": {"CommandLine": "next"}}}]})
            hist.append({"role": "user", "parts": [{"functionResponse": {"id": "c0", "name": "run_command", "response": {"output": "ok"}}}]})
            res2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_runaway_direct",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(res2["compacted"])
            self.assertFalse(res2["compact_fresh"])
            self.assertFalse(res2["compact_extended"])
            self.assertEqual(res2["compact_boundary"], 30)

    def test_post_epoch_suffix_defers_between_compact_min_and_runaway_240k(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=14_000,
                extend_min=20,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            # Establish Epoch 1 at compact_min_chars=240_000
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Epoch 1 task"}]}]
            for i in range(25):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"e{i}", "name": "run_command", "args": {"CommandLine": f"step {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"e{i}", "name": "run_command", "response": {"output": f"epoch1 {i} " * 1_600}}}]})
            hist.append({"role": "model", "parts": [{"text": "Epoch 1 done."}]})
            hist.append({"role": "user", "parts": [{"text": "Continue work"}]})

            r1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg240",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(r1["compacted"])
            self.assertTrue(r1["compact_fresh"])
            prev_k = r1["compact_boundary"]
            self.assertGreater(prev_k, 0)

            # Grow post-epoch suffix to ~310k chars (>= 240k compact_min_chars, < 480k runaway_chars)
            # while delta_msgs < 48: must NOT freeze suffix prefix and cause double cache bust.
            for i in range(18):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"p{i}", "name": "run_command", "args": {"CommandLine": f"post {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"p{i}", "name": "run_command", "response": {"output": (f"post {i} detail\n" * 1_150)}}}]})

            r2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg240",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(r2["compacted"])
            self.assertFalse(r2["compact_extended"])
            self.assertFalse(r2["fresh"])
            self.assertFalse(r2["extended"])
            self.assertEqual(r2["compact_boundary"], prev_k)
            self.assertEqual(r2["boundary"], prev_k)

            # Crossing compact_min_messages=48 at the compaction boundary compacts in a single clean epoch extension.
            for i in range(18, 34):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"p{i}", "name": "run_command", "args": {"CommandLine": f"post {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"p{i}", "name": "run_command", "response": {"output": (f"post {i} detail\n" * 600)}}}]})

            r3 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg240",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(r3["compacted"])
            self.assertTrue(r3["compact_extended"])
            self.assertGreater(r3["compact_boundary"], prev_k)

    def test_restart_or_idle_turn_preserves_suffix_defer_threshold_on_existing_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=14_000,
                extend_min=20,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Epoch 1 task"}]}]
            for i in range(25):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"e{i}", "name": "run_command", "args": {"CommandLine": f"step {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"e{i}", "name": "run_command", "response": {"output": f"epoch1 {i} " * 1_600}}}]})
            hist.append({"role": "model", "parts": [{"text": "Epoch 1 done."}]})
            hist.append({"role": "user", "parts": [{"text": "Continue work"}]})

            r1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg240",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(r1["compacted"])
            self.assertTrue(r1["compact_fresh"])
            prev_k = r1["compact_boundary"]

            # Post-epoch suffix of ~110k chars (> 80k idle threshold, < 480k normal defer)
            # with delta_msgs < idle_compact_min_messages (24): restart/idle must NOT
            # lower suffix_defer_chars to 80k and freeze a partial suffix prefix.
            for i in range(8):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"r{i}", "name": "run_command", "args": {"CommandLine": f"run {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"r{i}", "name": "run_command", "response": {"output": (f"restart {i} line\n" * 1_000)}}}]})

            r2 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg240",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=8,
                restart_compact=True,
                idle_compact_min_chars=80_000,
                idle_compact_min_messages=24,
            )
            self.assertTrue(r2["compacted"])
            self.assertFalse(r2["compact_extended"])
            self.assertFalse(r2["restart_compacted"])
            self.assertFalse(r2["fresh"])
            self.assertFalse(r2["extended"])
            self.assertEqual(r2["compact_boundary"], prev_k)
            self.assertEqual(r2["boundary"], prev_k)

    def test_auto_compact_skips_partial_prefix_fallback_and_recovers_ancient_orphan_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "epochs.json"),
                tail_keep=8,
                min_messages=14,
                min_chars=14_000,
                extend_min=20,
                extend_min_chars=56_000,
                extend_force_chars=140_000,
                min_rewrite_savings_chars=16_000,
            )
            # Case A: 420k chars (< 480k runaway, < 48 compactable msgs) with compact_min_chars=240_000
            # must DEFER cleanly instead of freezing a partial _apply_prefix that causes a double
            # prefix-cache bust; once history grows past 480k / 48 compactable msgs it compacts
            # directly via epoch compaction in one shot.
            hist_long: list[dict] = [{"role": "user", "parts": [{"text": "Investigate big repo"}]}]
            for i in range(28):
                hist_long.append({"role": "model", "parts": [{"functionCall": {"id": f"c{i}", "name": "run_command", "args": {"CommandLine": f"cmd {i}"}}}]})
                hist_long.append({"role": "user", "parts": [{"functionResponse": {"id": f"c{i}", "name": "run_command", "response": {"output": f"out {i} " * 2_500}}}]})
            r_defer = rw.apply(
                hist_long,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_nopartial",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=8,
            )
            self.assertFalse(r_defer["fresh"])
            self.assertFalse(r_defer["extended"])
            self.assertFalse(r_defer["compacted"])
            self.assertEqual(r_defer["boundary"], 0)

            for i in range(28, 36):
                hist_long.append({"role": "model", "parts": [{"functionCall": {"id": f"c{i}", "name": "run_command", "args": {"CommandLine": f"cmd {i}"}}}]})
                hist_long.append({"role": "user", "parts": [{"functionResponse": {"id": f"c{i}", "name": "run_command", "response": {"output": f"out {i} " * 2_500}}}]})
            r_long = rw.apply(
                hist_long,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_nopartial",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(r_long["compacted"])
            self.assertTrue(r_long["compact_fresh"])
            self.assertFalse(r_long["extended"])

            # Case B: Ancient cancelled/orphaned functionCall in early turn must NOT brick
            # epoch compaction when later turns accumulate balanced tool calls past threshold.
            hist_orphan: list[dict] = [
                {"role": "user", "parts": [{"text": "Start task"}]},
                {"role": "model", "parts": [{"functionCall": {"id": "orphan_1", "name": "run_command", "args": {"CommandLine": "sleep 99"}}}]},
                {"role": "model", "parts": [{"text": "User cancelled command; continuing."}]},
                {"role": "user", "parts": [{"text": "Continue next phase"}]},
            ]
            for i in range(26):
                hist_orphan.append({"role": "model", "parts": [{"functionCall": {"id": f"o{i}", "name": "run_command", "args": {"CommandLine": f"step {i}"}}}]})
                hist_orphan.append({"role": "user", "parts": [{"functionResponse": {"id": f"o{i}", "name": "run_command", "response": {"output": f"orphan_ok {i} " * 2_000}}}]})
            r_orphan = rw.apply(
                hist_orphan,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_orphan",
                compact_min_messages=48,
                compact_min_chars=240_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(r_orphan["compacted"])
            self.assertTrue(r_orphan["compact_fresh"])
            self.assertGreater(r_orphan["compact_boundary"], 4)

    def test_tail_read_dedup_ignores_error_responses_and_archived_stubs(self) -> None:
        from frostbyte.tail_condenser import _plan_dedup_targets

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=20,
                min_chars=240_000,
                presend_condense_min_chars=0,
                tail_read_dedup=True,
                model_condense_min_chars=0,
            )
            valid_body = "\n".join(f"line_{i} = {i}  # valid file content" for i in range(40))
            slice_body = "\n".join(f"line_{i} = {i}  # valid slice content" for i in range(15))
            err_padding = "x" * 450

            # 1. Failed full read_file (status >= 400, error, isError, tool-exec string) must NOT
            #    poison seen_full/seen_rng/seen_sha for subsequent valid reads of the same file.
            for idx_case, err_resp in enumerate(
                [
                    {"status": 404, "output": f"Not found: {err_padding}"},
                    {"status_code": 400, "output": f"Bad request: {err_padding}"},
                    {"error": f"Encountered error in tool execution: missing {err_padding}"},
                    {"isError": True, "content": [{"type": "text", "text": f"Missing file {err_padding}"}]},
                    {"output": f"Encountered error in tool execution: file does not exist ({err_padding})"},
                ]
            ):
                contents = [
                    {
                        "role": "user",
                        "parts": [
                            {"functionCall": {"id": f"e{idx_case}", "name": "read_file", "args": {"Path": "src/target.py"}}},
                            {"functionResponse": {"id": f"e{idx_case}", "name": "read_file", "response": err_resp}},
                        ],
                    },
                    {"role": "model", "parts": [{"text": "Retrying read."}]},
                    {
                        "role": "user",
                        "parts": [
                            {"functionCall": {"id": f"v{idx_case}", "name": "read_file", "args": {"Path": "src/target.py"}}},
                            {"functionResponse": {"id": f"v{idx_case}", "name": "read_file", "response": {"output": valid_body}}},
                        ],
                    },
                    {"role": "model", "parts": [{"text": "Checking slice too."}]},
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionCall": {
                                    "id": f"s{idx_case}",
                                    "name": "read_file",
                                    "args": {"Path": "src/target.py", "StartLine": 1, "EndLine": 15},
                                }
                            },
                            {"functionResponse": {"id": f"s{idx_case}", "name": "read_file", "response": {"output": slice_body}}},
                        ],
                    },
                ]
                res = rw.apply(contents)
                # The valid full read at msg #3 must stay verbatim (never deduped against error at msg #1)
                self.assertEqual(
                    res["contents"][2]["parts"][1]["functionResponse"]["response"]["output"],
                    valid_body,
                    msg=f"case {idx_case} poisoned valid read with {err_resp!r}",
                )
                # The subsequent slice read at msg #5 should dedup against msg #3 (the valid read), NOT msg #1!
                slice_out = res["contents"][4]["parts"][1]["functionResponse"]["response"]["output"]
                self.assertIn("[deduped:", slice_out)
                self.assertIn("msg #3", slice_out)

            # 2. Valid full read followed by an error read must NOT replace the error with [deduped: ...]
            valid_then_err = [
                {
                    "role": "user",
                    "parts": [
                        {"functionCall": {"id": "ok1", "name": "read_file", "args": {"Path": "src/deleted.py"}}},
                        {"functionResponse": {"id": "ok1", "name": "read_file", "response": {"output": valid_body}}},
                    ],
                },
                {"role": "model", "parts": [{"text": "Trying again after external change."}]},
                {
                    "role": "user",
                    "parts": [
                        {"functionCall": {"id": "err2", "name": "read_file", "args": {"Path": "src/deleted.py"}}},
                        {
                            "functionResponse": {
                                "id": "err2",
                                "name": "read_file",
                                "response": {"status": 404, "error": f"file does not exist {err_padding}"},
                            }
                        },
                    ],
                },
            ]
            res_vte = rw.apply(valid_then_err)
            self.assertEqual(
                res_vte["contents"][2]["parts"][1]["functionResponse"]["response"],
                {"status": 404, "error": f"file does not exist {err_padding}"},
            )

            # 3. Intra-message parts tail dedup (n < 3) must also ignore error responses
            intra_msg = [
                {"role": "user", "parts": [{"text": "Subagent task"}]},
                {
                    "role": "user",
                    "parts": [
                        {"functionCall": {"id": "ir0", "name": "read_file", "args": {"Path": "src/intra.py"}}},
                        {
                            "functionResponse": {
                                "id": "ir0",
                                "name": "read_file",
                                "response": {"status": 500, "output": f"server error {err_padding}"},
                            }
                        },
                        {"functionCall": {"id": "ir1", "name": "read_file", "args": {"Path": "src/intra.py"}}},
                        {"functionResponse": {"id": "ir1", "name": "read_file", "response": {"output": valid_body}}},
                    ],
                },
            ]
            res_intra = rw.apply(intra_msg)
            self.assertEqual(res_intra["contents"][1]["parts"][3]["functionResponse"]["response"]["output"], valid_body)

            # 4. _plan_dedup_targets (reverse-order superseding) must NOT let a later error supersede an earlier valid read
            resp_targets, _ = _plan_dedup_targets(valid_then_err, msg_offset=0, label_unit="msg")
            self.assertEqual(resp_targets, {})

            # 5. Archived ContextStore stub for a full read must NOT set seen_full for later sub-range reads
            archived_stub = (
                "line_0 = 0\n\n"
                "[frostbyte: archived in ContextStore source #9 (20,000 B, 12 chunks). "
                "Query via fb_search(source_id=9, queries=[...])]\n\n"
                + ("tail_line\n" * 40)
            )
            archived_then_slice = [
                {
                    "role": "user",
                    "parts": [
                        {"functionCall": {"id": "a0", "name": "read_file", "args": {"Path": "src/big.py"}}},
                        {"functionResponse": {"id": "a0", "name": "read_file", "response": {"output": archived_stub}}},
                    ],
                },
                {"role": "model", "parts": [{"text": "Need middle slice."}]},
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "a1",
                                "name": "read_file",
                                "args": {"Path": "src/big.py", "StartLine": 200, "EndLine": 250},
                            }
                        },
                        {"functionResponse": {"id": "a1", "name": "read_file", "response": {"output": slice_body}}},
                    ],
                },
            ]
            res_arch = rw.apply(archived_then_slice)
            self.assertEqual(res_arch["contents"][2]["parts"][1]["functionResponse"]["response"]["output"], slice_body)

    def test_auto_compact_skips_runaway_kept_tail_on_keep_recent_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                compact_store=FrozenPrefixStore(tmp_path / "epochs.json"),
                tail_keep=4,
                min_messages=10,
                min_rewrite_savings_chars=16_000,
            )
            # Build 10 user turns where turns 2..9 each carry ~90k chars of tool outputs (~720k > runaway 320k).
            # With compact_keep_recent_turns=8 and compact_min_chars=80k, _find_compaction_target returns turn 2,
            # which would leave ~720k chars uncompacted! The compactor must advance past turns 2..6 in a single
            # step so the kept tail stays < runaway_chars (320k).
            hist: list[dict] = []
            turn_starts: list[int] = []
            for t in range(10):
                turn_starts.append(len(hist))
                hist.append({"role": "user", "parts": [{"text": f"Task turn {t}"}]})
                for j in range(3):
                    hist.append(
                        {
                            "role": "model",
                            "parts": [{"functionCall": {"id": f"t{t}c{j}", "name": "run_command", "args": {"CommandLine": f"cmd {t}_{j}"}}}],
                        }
                    )
                    hist.append(
                        {
                            "role": "user",
                            "parts": [
                                {
                                    "functionResponse": {
                                        "id": f"t{t}c{j}",
                                        "name": "run_command",
                                        "response": {"output": f"turn {t} step {j} payload\n" * 1200},
                                    }
                                }
                            ],
                        }
                    )
                hist.append({"role": "model", "parts": [{"text": f"Completed turn {t}."}]})
            hist.append({"role": "user", "parts": [{"text": "Proceed to next step"}]})

            res = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_runaway_tail",
                compact_min_messages=12,
                compact_min_chars=80_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(res["compacted"])
            self.assertTrue(res["compact_fresh"])
            cbnd = int(res["compact_boundary"])
            # Must advance past turn 2 (turn_starts[2]) AND keep remaining tail < runaway_chars (320_000).
            self.assertGreater(cbnd, turn_starts[5])
            kept_tail_chars = sum(len(json.dumps(m)) for m in hist[cbnd:])
            self.assertLess(kept_tail_chars, 320_000)

            # Next turn with tiny delta must reuse the epoch (no second cache-busting step forward!)
            hist2 = hist + [{"role": "model", "parts": [{"text": "All clear."}]}]
            res2 = rw.apply(
                hist2,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_runaway_tail",
                compact_min_messages=12,
                compact_min_chars=80_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(res2["compacted"])
            self.assertFalse(res2["compact_fresh"])
            self.assertFalse(res2["compact_extended"])
            self.assertEqual(int(res2["compact_boundary"]), cbnd)

    def test_prefix_call_balance_matches_reference(self) -> None:
        from frostbyte.epoch_compactor import (
            _all_tool_calls_balanced,
            _compute_prefix_call_balance,
        )

        hist = [
            {"role": "user", "parts": [{"text": "Start"}]},
            {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "read_file", "args": {"Path": "a"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "read_file", "response": {"output": "ok"}}}]},
            # Ancient unmatched call at idx=3
            {"role": "model", "parts": [{"functionCall": {"id": "orphan_call", "name": "run_command", "args": {"CommandLine": "x"}}}]},
            {"role": "user", "parts": [{"text": "cancelled"}]},
            # Orphan response without call at idx=5
            {"role": "user", "parts": [{"functionResponse": {"id": "ghost_resp", "name": "read_file", "response": {"output": "x"}}}]},
            # Two parallel calls matched across two responses
            {
                "role": "model",
                "parts": [
                    {"functionCall": {"id": "p1", "name": "a", "args": {}}},
                    {"functionCall": {"id": "p2", "name": "b", "args": {}}},
                ],
            },
            {"role": "user", "parts": [{"functionResponse": {"id": "p1", "name": "a", "response": {"ok": 1}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "p2", "name": "b", "response": {"ok": 2}}}]},
            {"role": "model", "parts": [{"text": "Done"}]},
        ]
        all_bal, ancient_max_pos, max_unmatched_fc_pos, max_orphan_fr_pos = _compute_prefix_call_balance(hist)
        self.assertEqual(len(all_bal), len(hist) + 1)
        self.assertEqual(len(ancient_max_pos), len(hist) + 1)
        self.assertEqual(max_unmatched_fc_pos, 3)
        self.assertEqual(max_orphan_fr_pos, 5)
        for idx in range(len(hist) + 1):
            self.assertEqual(all_bal[idx], _all_tool_calls_balanced(hist[:idx]), f"mismatch all_bal at idx={idx}")
        # At idx=4..6, unmatched call at 3 is pending; at idx=7..8, p1/p2 at 6 are pending; at idx=9..10, max pending is 3
        self.assertEqual(ancient_max_pos[3], -2)
        self.assertEqual(ancient_max_pos[4], 3)
        self.assertEqual(ancient_max_pos[7], 6)
        self.assertEqual(ancient_max_pos[9], 3)
        self.assertEqual(ancient_max_pos[10], 3)

    def test_large_history_epoch_reuse_stays_fast(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                compact_store=FrozenPrefixStore(tmp_path / "epochs.json"),
                tail_keep=4,
                min_messages=10,
                min_rewrite_savings_chars=16_000,
            )
            hist: list[dict] = [
                {"role": "user", "parts": [{"text": "Start"}]},
                {"role": "model", "parts": [{"functionCall": {"id": "orphan_0", "name": "read_file", "args": {"Path": "a.py"}}}]},
                {"role": "user", "parts": [{"text": "cancelled"}]},
                {"role": "model", "parts": [{"text": "ok"}]},
            ]
            for i in range(520):
                hist.append({"role": "user", "parts": [{"text": f"Turn {i}"}]})
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"id_{i}", "name": "run_command", "args": {"CommandLine": f"c {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"id_{i}", "name": "run_command", "response": {"output": "payload " * 200}}}]})
                hist.append({"role": "model", "parts": [{"text": f"Done {i}."}]})

            res1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_fast",
                compact_min_messages=48,
                compact_min_chars=120_000,
                compact_keep_recent_turns=8,
            )
            self.assertTrue(res1["compacted"])
            self.assertTrue(res1["compact_fresh"])

            hist2 = hist + [{"role": "user", "parts": [{"text": "Next"}]}]
            t0 = time.perf_counter()
            res2 = rw.apply(
                hist2,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_fast",
                compact_min_messages=48,
                compact_min_chars=120_000,
                compact_keep_recent_turns=8,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(res2["compacted"])
            self.assertFalse(res2["compact_fresh"])
            self.assertEqual(res2["compact_boundary"], res1["compact_boundary"])
            self.assertLess(elapsed_ms, 500.0)


class TestSmartTailCondensation(unittest.TestCase):
    def test_structural_json_compression_preserves_head_tail_and_anomalies(self) -> None:
        from frostbyte.tail_condenser import _summarize_part

        items = [{"path": f"src/file_{i}.py", "line": i, "status": "ok"} for i in range(30)]
        items[14] = {"path": "src/broken.py", "line": 42, "status": "error: syntax"}
        part = {
            "functionResponse": {
                "name": "grep_search",
                "response": {"output": json.dumps(items)},
            }
        }
        out = _summarize_part(
            part,
            text_threshold=400,
            response_budget=800,
            condense_fn=lambda t, b: t[:b],
        )
        rendered = out["functionResponse"]["response"]["output"]
        self.assertIn("_frostbyte_omitted", rendered)
        self.assertIn("src/file_0.py", rendered)
        self.assertIn("src/broken.py", rendered)
        self.assertIn("src/file_29.py", rendered)

    def test_semantic_edit_diff_summary_for_target_replacement_pair(self) -> None:
        from frostbyte.tail_condenser import _condense_call_args

        target = "\n".join([f"line_{i} = {i}" for i in range(25)])
        replacement = "\n".join([f"line_{i} = {i}" if i != 12 else "line_12 = 999  # fixed" for i in range(25)])
        args = {
            "Path": "D:/repo/app.py",
            "Target": target,
            "Replacement": replacement,
        }
        new_args, changed = _condense_call_args(
            args,
            budget=200,
            condense_fn=lambda t, b: t[:b],
            tier="all",
        )
        self.assertTrue(changed)
        self.assertEqual(new_args["Target"], "[see diff summary in Replacement]")
        self.assertIn("[frostbyte: diff path=app.py -1/+1L]", new_args["Replacement"])
        self.assertIn("+line_12 = 999  # fixed", new_args["Replacement"])

    def test_failed_attempt_traceback_folding_keeps_error_signature(self) -> None:
        from frostbyte.tail_condenser import _summarize_part

        frames = "\n".join([f'  File "src/mod_{i}.py", line {10 + i}, in fn_{i}\n    call_{i}()' for i in range(15)])
        tb = (
            "Command exited with code 1.\n"
            "Duration: 3s\n"
            "Traceback (most recent call last):\n"
            f"{frames}\n"
            "AssertionError: expected 200 != 500\n"
            "FAILED tests/test_api.py::test_health - AssertionError\n"
        )
        part = {
            "functionResponse": {
                "name": "run_command",
                "response": {"output": tb},
            }
        }
        out = _summarize_part(
            part,
            text_threshold=400,
            response_budget=600,
            condense_fn=lambda t, b: t[:b],
        )
        rendered = out["functionResponse"]["response"]["output"]
        self.assertIn("Command exited with code 1.", rendered)
        self.assertIn("traceback/log lines folded", rendered)
        self.assertIn("AssertionError: expected 200 != 500", rendered)
        self.assertIn("FAILED tests/test_api.py::test_health", rendered)

    def test_compaction_preserves_exact_defined_symbols_across_edits(self) -> None:
        from frostbyte.epoch_compactor import build_compaction_pair, build_llm_compaction_prompt

        seg = [
            {"role": "user", "parts": [{"text": "Implement JSON compression and diff summary"}]},
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": "edit_file",
                            "args": {
                                "Path": "src/frostbyte/tail_condenser.py",
                                "Replacement": (
                                    "# header comment\n"
                                    "def _make_edit_diff_summary(target, replacement):\n"
                                    "    return ''\n"
                                    "def _compress_json_list(items):\n"
                                    "    return items\n"
                                    "# footer\n"
                                ),
                            },
                        }
                    },
                    {
                        "functionCall": {
                            "name": "edit_file",
                            "args": {
                                "Path": "src/frostbyte/tail_condenser.py",
                                "Edits": [
                                    {
                                        "Target": "old",
                                        "Replacement": (
                                            "class Helper:\n"
                                            "    def _fold_traceback_or_logs(self, text):\n"
                                            "        return text\n"
                                        ),
                                    }
                                ],
                            },
                        }
                    },
                ],
            },
            {"role": "user", "parts": [{"text": "ok"}]},
            {"role": "model", "parts": [{"text": "done"}]},
        ]
        pair, _ = build_compaction_pair(seg, budget=4000)
        det_text = pair[0]["parts"][0]["text"]
        self.assertIn("syms=[_make_edit_diff_summary, _compress_json_list, Helper, _fold_traceback_or_logs]", det_text)

        prompt = build_llm_compaction_prompt(seg, budget=8000)
        self.assertIn("syms=[_make_edit_diff_summary, _compress_json_list, Helper, _fold_traceback_or_logs]", prompt)
        self.assertIn("NEVER guess, paraphrase, or invent symbol names", prompt)
        self.assertIn("NEVER output both tags on one item", prompt)

    def test_compaction_extracts_symbols_from_mcp_fb_apply_edits(self) -> None:
        from frostbyte.epoch_compactor import build_compaction_pair

        seg = [
            {"role": "user", "parts": [{"text": "Edit two files via fb_apply_edits"}]},
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "frostbyte",
                                "ToolName": "fb_apply_edits",
                                "Arguments": {
                                    "edits": [
                                        {
                                            "path": "src/a.py",
                                            "target": "old_a",
                                            "replacement": "def helper_a():\n    return 1\n",
                                        },
                                        {
                                            "path": "src/b.py",
                                            "target": "old_b",
                                            "replacement": "class HelperB:\n    def run(self):\n        pass\n",
                                        },
                                    ]
                                },
                            },
                        }
                    }
                ],
            },
            {"role": "user", "parts": [{"text": "ok"}]},
            {"role": "model", "parts": [{"text": "done"}]},
        ]
        pair, _ = build_compaction_pair(seg, budget=4000)
        det_text = pair[0]["parts"][0]["text"]
        self.assertIn("`src/a.py` (fb_apply_edits", det_text)
        self.assertIn("syms=[helper_a]", det_text)
        self.assertIn("`src/b.py` (fb_apply_edits", det_text)
        self.assertIn("syms=[HelperB, run]", det_text)

    def test_compaction_extracts_read_symbol_map(self) -> None:
        from frostbyte.epoch_compactor import build_compaction_pair, build_llm_compaction_prompt

        seg = [
            {"role": "user", "parts": [{"text": "Inspect symbols before editing"}]},
            {
                "role": "model",
                "parts": [
                    {"functionCall": {"id": "r1", "name": "read_file", "args": {"Path": "src/core.py"}}},
                    {
                        "functionCall": {
                            "id": "r2",
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "frostbyte",
                                "ToolName": "fb_batch_search",
                                "Arguments": {"queries": ["_compact_gate"]},
                            },
                        }
                    },
                    {
                        "functionCall": {
                            "id": "r3",
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "codebase-memory",
                                "ToolName": "get_file_outline",
                                "Arguments": {"file_path": "src/graph.py"},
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
                            "id": "r1",
                            "name": "read_file",
                            "response": {
                                "output": "Showing lines 1-20\n1: class CoreEngine:\n2:     def run_loop(self):\n3:         pass\n"
                            },
                        }
                    },
                    {
                        "functionResponse": {
                            "id": "r2",
                            "name": "call_mcp_tool",
                            "response": {
                                "output": "src/mitm_summarizer.py:1451:def _compact_gate(delta_msgs: int, span_chars: int) -> bool:\n"
                            },
                        }
                    },
                    {
                        "functionResponse": {
                            "id": "r3",
                            "name": "call_mcp_tool",
                            "response": {
                                "output": "[frostbyte outline: src/graph.py (3 symbols)]\nclass | GraphStore\nmethod | GraphStore.query\n"
                            },
                        }
                    },
                ],
            },
            {"role": "model", "parts": [{"text": "Read core and outline."}]},
        ]
        pair, _ = build_compaction_pair(seg, budget=4_000)
        det_text = pair[0]["parts"][0]["text"]
        self.assertIn("`src/core.py` (read_syms=[CoreEngine, run_loop])", det_text)
        self.assertIn("`src/mitm_summarizer.py` (read_syms=[_compact_gate])", det_text)
        self.assertIn("`src/graph.py` (read_syms=[GraphStore, GraphStore.query])", det_text)

        prompt = build_llm_compaction_prompt(seg, budget=8_000)
        self.assertIn("read_syms=[CoreEngine, run_loop]", prompt)
        self.assertIn("`read_syms=[...]`", prompt)

    def test_recursive_epoch_chaining_consolidates_when_depth_exceeds_3(self) -> None:
        from frostbyte.epoch_compactor import (
            build_compaction_pair,
            build_llm_compaction_pair,
            build_llm_compaction_prompt,
            extract_compact_chain_depth,
        )

        # Simulate a prior summary already at chain_depth=3 with repeated edits & noisy commands
        prior_epoch3 = (
            "[FROSTBYTE_AUTO_COMPACT format=v2.1 mode=llm chain_depth=3 compacted_messages=120 raw_chars=400000 thought_sig_chars=80000]\n"
            "## User Goals & Constraints\n"
            "- Root Goal: Stabilize prefix cache and context compaction.\n"
            "- Mid Goal: Check JSON list folding.\n"
            "- Latest Goal: Verify verification-gated micro-compaction.\n"
            "## Exact Files & Symbols Modified / Verified\n"
            "- `src/frostbyte/epoch_compactor.py` (edit_file, 10L/400B sha256:11111111 syms=[old_sym])\n"
            "- `src/frostbyte/epoch_compactor.py` (edit_file, 20L/900B sha256:22222222 syms=[new_sym])\n"
            "## Architectural & Design Decisions\n"
            "- Keep epoch boundaries balanced `[IMPLEMENTED]`.\n"
            "## Command, Test & Tool Outcomes\n"
            "- `pytest -k old1` -> failed\n"
            "- `pytest -k old2` -> passed\n"
            "## Open Tasks & Next Steps\n"
            "- Run full regression suite.\n"
        )
        self.assertEqual(extract_compact_chain_depth(prior_epoch3), 3)

        new_seg = [
            {"role": "user", "parts": [{"text": "Finish remaining checks"}]},
            {"role": "model", "parts": [{"text": "All remaining checks passed."}]},
        ]
        pair, _ = build_compaction_pair(new_seg, budget=4_000, prior_summary=prior_epoch3)
        det_text = pair[0]["parts"][0]["text"]
        self.assertIn("chain_depth=4", det_text)
        self.assertIn("## Consolidated Epoch Archive (epochs 1..3)", det_text)
        # Deduplicated file entry retains latest sha256:22222222 and merges old_sym + new_sym
        self.assertIn("sha256:22222222", det_text)
        self.assertNotIn("sha256:11111111", det_text)
        self.assertIn("old_sym", det_text)
        self.assertIn("new_sym", det_text)

        prompt = build_llm_compaction_prompt(new_seg, budget=6_000, prior_summary=prior_epoch3)
        self.assertIn("### Prior State Handoff (Consolidated Epochs 1..3)", prompt)
        self.assertIn("spans 3 compacted epochs", prompt)

        llm_pair, _ = build_llm_compaction_pair("Final summary", new_seg, budget=4_000, chain_depth=4)
        self.assertIn("chain_depth=4", llm_pair[0]["parts"][0]["text"])

    def test_verification_gated_micro_compaction(self) -> None:
        from frostbyte.epoch_compactor import detect_verified_success_in_tail

        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_keep=4,
                min_messages=8,
                min_chars=4_000,
                extend_min=10,
                extend_min_chars=20_000,
                extend_force_chars=50_000,
                min_rewrite_savings_chars=4_000,
            )
            # Build a single-turn debugging loop (~55k chars total, well below 160k compact_min_chars)
            # ending with a passing pytest run after earlier failures.
            hist: list[dict] = [
                {"role": "user", "parts": [{"text": "Fix the parser bug and run pytest"}]},
            ]
            for i in range(4):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"e{i}", "name": "edit_file", "args": {"Path": "parser.py", "Target": "x", "Replacement": f"def fix_{i}():\n    return {i}\n"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"e{i}", "name": "edit_file", "response": {"output": "Applied edit\n" + ("diff line\n" * 600)}}}]})
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"t{i}", "name": "run_command", "args": {"CommandLine": "python -m pytest tests/test_parser.py -q"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"t{i}", "name": "run_command", "response": {"output": "FAILED tests/test_parser.py::test_edge - AssertionError\n" + ("traceback line\n" * 500)}}}]})
            # Final passing verification turn
            hist.append({"role": "model", "parts": [{"functionCall": {"id": "pass1", "name": "run_command", "args": {"CommandLine": "python -m pytest tests/test_parser.py -q"}}}]})
            hist.append({"role": "user", "parts": [{"functionResponse": {"id": "pass1", "name": "run_command", "response": {"output": "Command exited with code 0.\n12 passed in 0.42s\n"}}}]})

            vinfo = detect_verified_success_in_tail(hist)
            self.assertIsNotNone(vinfo)
            self.assertGreaterEqual(int(vinfo["prior_failures"]), 1)

            # With verify_compact=False, 55k < compact_min_chars=160k so no compaction happens
            res_off = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_v_off",
                compact_min_messages=40,
                compact_min_chars=160_000,
                compact_summary_budget=4_000,
                compact_keep_recent_turns=2,
                verify_compact=False,
            )
            self.assertFalse(res_off["compacted"])

            # With verify_compact=True, micro-compaction fires at verified pass boundary,
            # keeping the passing test call + response verbatim in the tail!
            res_on = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg_v_on",
                compact_min_messages=40,
                compact_min_chars=160_000,
                compact_summary_budget=4_000,
                compact_keep_recent_turns=2,
                verify_compact=True,
                verify_compact_min_chars=30_000,
                verify_compact_min_messages=10,
            )
            self.assertTrue(res_on["compacted"])
            self.assertTrue(res_on.get("verify_compacted"))
            self.assertEqual(res_on["contents"][-2:], hist[-2:])
            self.assertIn("syms=[fix_0, fix_1, fix_2, fix_3]", res_on["contents"][0]["parts"][0]["text"])

            # If a subsequent command fails after the pass, detect_verified_success_in_tail returns None
            hist_fail_after = list(hist) + [
                {"role": "model", "parts": [{"functionCall": {"id": "f_after", "name": "run_command", "args": {"CommandLine": "python -m pytest -q"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "f_after", "name": "run_command", "response": {"output": "Command exited with code 1.\n1 failed\n"}}}]},
            ]
            self.assertIsNone(detect_verified_success_in_tail(hist_fail_after))

    def test_verify_compact_cooldown_and_boundary_guard_prevents_double_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                tail_keep=4,
                min_messages=8,
                min_chars=4_000,
                min_rewrite_savings_chars=4_000,
            )
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Fix bug"}]}]
            for i in range(4):
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"e{i}", "name": "edit_file", "args": {"Path": "a.py", "Target": "x", "Replacement": f"def f{i}(): return {i}"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"e{i}", "name": "edit_file", "response": {"output": "Applied\n" + ("d\n" * 1200)}}}]})
                hist.append({"role": "model", "parts": [{"functionCall": {"id": f"t{i}", "name": "run_command", "args": {"CommandLine": "pytest"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"id": f"t{i}", "name": "run_command", "response": {"output": "FAILED\n" + ("tb\n" * 1000)}}}]})
            hist.append({"role": "model", "parts": [{"functionCall": {"id": "p1", "name": "run_command", "args": {"CommandLine": "pytest"}}}]})
            hist.append({"role": "user", "parts": [{"functionResponse": {"id": "p1", "name": "run_command", "response": {"output": "Command exited with code 0.\n10 passed\n"}}}]})

            r1 = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg",
                compact_min_messages=80,
                compact_min_chars=300_000,
                compact_summary_budget=4_000,
                compact_keep_recent_turns=2,
                verify_compact=True,
                verify_compact_min_chars=25_000,
                verify_compact_min_messages=10,
                verify_compact_cooldown_sec=180,
                now_ts=1000.0,
            )
            self.assertTrue(r1["compacted"])
            self.assertTrue(r1["compact_fresh"])
            b1 = r1["compact_boundary"]

            # Add another debugging loop + pass (>= 25k new chars), still inside 180s cooldown -> NO double-reset!
            hist2 = list(hist)
            for i in range(4, 8):
                hist2.append({"role": "model", "parts": [{"functionCall": {"id": f"e{i}", "name": "edit_file", "args": {"Path": "a.py", "Target": "x", "Replacement": f"def f{i}(): return {i}"}}}]})
                hist2.append({"role": "user", "parts": [{"functionResponse": {"id": f"e{i}", "name": "edit_file", "response": {"output": "Applied\n" + ("d\n" * 1200)}}}]})
                hist2.append({"role": "model", "parts": [{"functionCall": {"id": f"t{i}", "name": "run_command", "args": {"CommandLine": "pytest"}}}]})
                hist2.append({"role": "user", "parts": [{"functionResponse": {"id": f"t{i}", "name": "run_command", "response": {"output": "FAILED\n" + ("tb\n" * 1000)}}}]})
            hist2.append({"role": "model", "parts": [{"functionCall": {"id": "p2", "name": "run_command", "args": {"CommandLine": "pytest"}}}]})
            hist2.append({"role": "user", "parts": [{"functionResponse": {"id": "p2", "name": "run_command", "response": {"output": "Command exited with code 0.\n12 passed\n"}}}]})

            r2_cool = rw.apply(
                hist2,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg",
                compact_min_messages=80,
                compact_min_chars=300_000,
                compact_summary_budget=4_000,
                compact_keep_recent_turns=2,
                verify_compact=True,
                verify_compact_min_chars=25_000,
                verify_compact_min_messages=10,
                verify_compact_cooldown_sec=180,
                now_ts=1060.0,
            )
            self.assertFalse(r2_cool["compact_extended"])
            self.assertEqual(r2_cool["compact_boundary"], b1)

            # After 180s cooldown expires AND boundary guard clears -> allowed to extend epoch!
            r3_ready = rw.apply(
                hist2,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg",
                compact_min_messages=80,
                compact_min_chars=300_000,
                compact_summary_budget=4_000,
                compact_keep_recent_turns=2,
                verify_compact=True,
                verify_compact_min_chars=25_000,
                verify_compact_min_messages=10,
                verify_compact_cooldown_sec=180,
                now_ts=1200.0,
            )
            self.assertTrue(r3_ready["compact_extended"])
            self.assertGreater(r3_ready["compact_boundary"], b1)

    def test_append_only_tail_freezes_sent_messages_across_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=40,
                min_chars=240_000,
                tail_eager_min_chars=0,
                presend_condense_min_chars=2_000,
                tail_read_dedup=True,
                model_condense_min_chars=2_000,
                drop_old_thoughts=True,
            )
            noisy_out = "\n".join(f"[INFO] step {i} ok " + ("z" * 60) for i in range(60))
            hist1 = [
                {"role": "user", "parts": [{"text": "Run check"}]},
                {"role": "model", "parts": [{"thought": True, "text": "thinking " * 40}, {"functionCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "pytest"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "run_command", "response": {"output": noisy_out}}}]},
            ]
            r1 = rw.apply(hist1, session_key="sess_A")
            self.assertTrue(r1.get("tail_rewritten"))
            sent_t1 = r1["contents"]

            # Even if thresholds/settings tighten on Turn T+1, already-sent Turn T messages stay byte-identical
            rw.presend_condense_min_chars = 999_999
            rw.model_condense_min_chars = 999_999
            hist2 = hist1 + [
                {"role": "model", "parts": [{"text": "Looks good."}]},
                {"role": "user", "parts": [{"text": "Proceed"}]},
            ]
            r2 = rw.apply(hist2, session_key="sess_A")
            self.assertEqual(r2["contents"][:len(sent_t1)], sent_t1)
            self.assertFalse(r2.get("tail_rewritten"))

            # Different session_key does NOT reuse sess_A's frozen tail
            r_other = rw.apply(hist1, session_key="sess_B")
            self.assertNotEqual(r_other["contents"][2], sent_t1[2])

    def test_compact_break_even_guard_blocks_low_roi_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "compact.json"),
                min_messages=40,
                min_chars=240_000,
            )
            hist: list[dict] = []
            for i in range(12):
                hist.append({"role": "user", "parts": [{"text": f"Turn {i}: " + ("u" * 2400)}]})
                hist.append({"role": "model", "parts": [{"text": f"Reply {i}: " + ("m" * 2400)}]})
            hist.append({"role": "user", "parts": [{"text": "Next turn"}]})

            # With an artificially high savings ratio requirement (e.g. 80x), low-ROI compact is blocked
            r_blocked = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg",
                compact_min_messages=16,
                compact_min_chars=45_000,
                compact_summary_budget=12_000,
                compact_keep_recent_turns=2,
                verify_compact=False,
                compact_min_savings_ratio=80.0,
            )
            self.assertFalse(r_blocked["compacted"])

            # With standard 3.0x savings ratio, high-ROI compact proceeds
            r_ok = rw.apply(
                hist,
                auto_compact=True,
                model="gemini-4-hydrogen",
                context_config_hash="cfg",
                compact_min_messages=16,
                compact_min_chars=45_000,
                compact_summary_budget=12_000,
                compact_keep_recent_turns=2,
                verify_compact=False,
                compact_min_savings_ratio=3.0,
            )
            self.assertTrue(r_ok["compacted"])

    def test_prefix_rewrite_blocks_cache_bust_below_2_5x_resend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                tail_keep=6,
                min_messages=10,
                min_chars=10_000,
                min_rewrite_savings_chars=4_000,
            )
            hist: list[dict] = []
            for i in range(10):
                hist.append({"role": "user", "parts": [{"text": f"Turn {i}"}]})
                hist.append({"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"Path": f"f{i}.py"}}}]})
                hist.append({"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "\n".join(f"line {k}: ok" for k in range(300))}}}]})
                hist.append({"role": "model", "parts": [{"text": f"Done {i}"}]})

            # With base_prefix_chars=25_000, ~1.5x savings (< default 2.5x bust_out_chars)
            # must NOT bust the warm Gemini prefix cache.
            r_blocked = rw.apply(
                hist,
                auto_compact=False,
                model="gemini-4-hydrogen",
                base_prefix_chars=25_000,
            )
            self.assertFalse(r_blocked["fresh"])
            self.assertTrue(r_blocked.get("skipped"))

            # Lowering rewrite_bust_ratio explicitly below the actual savings ratio allows the rewrite.
            rw_low = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix_low.json"),
                tail_keep=6,
                min_messages=10,
                min_chars=10_000,
                min_rewrite_savings_chars=4_000,
                rewrite_bust_ratio=0.5,
            )
            r_allowed = rw_low.apply(
                hist,
                auto_compact=False,
                model="gemini-4-hydrogen",
                base_prefix_chars=25_000,
            )
            self.assertTrue(r_allowed["fresh"])

    def test_tail_transforms_deep_miss_protects_historical_eager_and_presend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "prefix.json"),
                tail_eager_min_chars=2_000,
                presend_condense_min_chars=2_000,
                drop_old_thoughts=True,
            )
            big_out = "\n".join(f"line {k}: verbose build log output payload data" for k in range(250))
            hist: list[dict] = [{"role": "user", "parts": [{"text": "Start audit"}]}]
            # msg[1..2]: deep historical large tool output + thought
            hist.append({"role": "model", "parts": [{"thought": True, "text": "T" * 1000}, {"functionCall": {"id": "c0", "name": "run_command", "args": {"CommandLine": "cmd0"}}}]})
            hist.append({"role": "user", "parts": [{"functionResponse": {"id": "c0", "name": "run_command", "response": {"output": big_out}}}]})
            for i in range(1, 10):
                hist.append({"role": "model", "parts": [{"text": f"step {i}"}]})
                hist.append({"role": "user", "parts": [{"text": f"next {i}"}]})
            # Recent tail (within last 4 messages): large tool output + latest user msg
            hist.append({"role": "model", "parts": [{"thought": True, "text": "R" * 1000}, {"functionCall": {"id": "c_new", "name": "run_command", "args": {"CommandLine": "cmd_new"}}}]})
            hist.append({"role": "user", "parts": [{"functionResponse": {"id": "c_new", "name": "run_command", "response": {"output": big_out}}}]})
            hist.append({"role": "user", "parts": [{"text": "Continue"}]})

            # Simulate empty _tail_frozen (restart / LRU eviction) with n - first_unfrozen > 16
            out, rewritten, _raw, _out_c, _th_rw, _pruned = rw._apply_tail_transforms(
                hist, start=0, session_key="deep-miss", tail_anchor="root"
            )
            self.assertTrue(rewritten)
            # Deep historical messages (msg[1] thought & msg[2] big run_command output) MUST remain intact
            self.assertEqual(out[1], hist[1])
            self.assertEqual(out[2], hist[2])
            # Recent tail messages (within n-4) SHOULD still be transformed
            self.assertNotEqual(out[-3], hist[-3])
            self.assertNotEqual(out[-2], hist[-2])

    def test_fold_failed_traceback_preserves_compiler_errors(self) -> None:
        from frostbyte.tail_condenser import _fold_failed_traceback

        build_log = "\n".join(
            [
                "Command exited with code 1.",
                "Building firmware target...",
                *[f"[ {i:2d}%] Compiling unit_{i}.c" for i in range(1, 35)],
                "src/main.c:44:9: error: 'adc_cfg' undeclared (first use in this function)",
                "src/driver.cpp(123): error C2065: 'DMA_CH0': undeclared identifier",
                "error[E0425]: cannot find value `sample_rate` in this scope",
                "undefined reference to `nsi_crc16`",
                "ninja: build stopped: subcommand failed.",
            ]
        )
        folded = _fold_failed_traceback(build_log, budget=700)
        self.assertIsNotNone(folded)
        assert folded is not None
        self.assertIn("src/main.c:44:9: error:", folded)
        self.assertIn("error C2065", folded)
        self.assertIn("error[E0425]", folded)
        self.assertIn("undefined reference to `nsi_crc16`", folded)

    def test_plan_dedup_targets_supersedes_reads_after_mcp_fb_apply_edits_and_keeps_verbatim(self) -> None:
        from frostbyte.tail_condenser import _plan_dedup_targets

        big_content = "def alpha():\n    return 42\n" * 20
        msgs = [
            {
                "role": "model",
                "parts": [{"functionCall": {"id": "r1", "name": "read_file", "args": {"Path": "src/a.py", "StartLine": 1, "EndLine": 50}}}],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "r1", "name": "read_file", "response": {"output": big_content}}}],
            },
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "id": "e1",
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "frostbyte",
                                "ToolName": "fb_apply_edits",
                                "Arguments": {"edits": [{"path": "src/a.py", "target": "42", "replacement": "99"}]},
                            },
                        }
                    }
                ],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "e1", "name": "call_mcp_tool", "response": {"result": "Applied 1 edit"}}}],
            },
        ]
        resp_targets, _ = _plan_dedup_targets(msgs, msg_offset=0, label_unit="msg")
        # Pre-edit read of src/a.py at msg[1] MUST be marked superseded by the fb_apply_edits write at msg[2]
        self.assertIn((1, 0), resp_targets)

        # Non-verbatim (ContextStore archived stub) ranged read must NOT supersede an earlier verbatim ranged read
        msgs_stub = [
            {
                "role": "model",
                "parts": [{"functionCall": {"id": "r1", "name": "read_file", "args": {"Path": "src/b.py", "StartLine": 1, "EndLine": 50}}}],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "r1", "name": "read_file", "response": {"output": big_content}}}],
            },
            {
                "role": "model",
                "parts": [{"functionCall": {"id": "r2", "name": "read_file", "args": {"Path": "src/b.py", "StartLine": 1, "EndLine": 50}}}],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": "r2",
                            "name": "read_file",
                            "response": {"output": "head\n[frostbyte: archived in ContextStore source #99 (20,000 B, 10 chunks)]\ntail"},
                        }
                    }
                ],
            },
        ]
        resp_targets_stub, _ = _plan_dedup_targets(msgs_stub, msg_offset=0, label_unit="msg")
        self.assertNotIn((1, 0), resp_targets_stub)

    def test_dedup_signed_fc_dry_run_failed_write_slices_and_list_call_args(self) -> None:
        from frostbyte.tail_condenser import _condense_call_args, _default_condense, _plan_dedup_targets

        big_content = "def foo():\n" + ("    x = 42\n" * 40)

        # 1. Signed functionCall parts (with sibling thoughtSignature) must still participate in dedup planning
        msgs_signed = [
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {"id": "r1", "name": "read_file", "args": {"Path": "src/signed.py", "StartLine": 1, "EndLine": 50}},
                        "thoughtSignature": "sig-read-1",
                    }
                ],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "r1", "name": "read_file", "response": {"output": big_content}}}],
            },
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {"id": "e1", "name": "edit_file", "args": {"Path": "src/signed.py", "Target": "42", "Replacement": "99"}},
                        "thoughtSignature": "sig-edit-1",
                    }
                ],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "e1", "name": "edit_file", "response": {"output": "Made 1 replacement"}}}],
            },
        ]
        resp_signed, _ = _plan_dedup_targets(msgs_signed, msg_offset=0, label_unit="msg")
        self.assertIn((1, 0), resp_signed)

        # 2. dry_run=True fb_apply_edits must NOT supersede earlier reads
        msgs_dry = [
            {
                "role": "model",
                "parts": [{"functionCall": {"id": "r1", "name": "read_file", "args": {"Path": "src/dry.py", "StartLine": 1, "EndLine": 50}}}],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "r1", "name": "read_file", "response": {"output": big_content}}}],
            },
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "id": "e1",
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "frostbyte",
                                "ToolName": "fb_apply_edits",
                                "Arguments": {"dry_run": True, "edits": [{"path": "src/dry.py", "target": "42", "replacement": "99"}]},
                            },
                        }
                    }
                ],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "e1", "name": "call_mcp_tool", "response": {"result": "Dry run ok"}}}],
            },
        ]
        resp_dry, _ = _plan_dedup_targets(msgs_dry, msg_offset=0, label_unit="msg")
        self.assertNotIn((1, 0), resp_dry)

        # 3. Failed edit_file response must NOT supersede earlier reads needed to retry
        msgs_fail_write = [
            {
                "role": "model",
                "parts": [{"functionCall": {"id": "r1", "name": "read_file", "args": {"Path": "src/fail.py", "StartLine": 1, "EndLine": 50}}}],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "r1", "name": "read_file", "response": {"output": big_content}}}],
            },
            {
                "role": "model",
                "parts": [{"functionCall": {"id": "e1", "name": "edit_file", "args": {"Path": "src/fail.py", "Target": "nope", "Replacement": "99"}}}],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "e1", "name": "edit_file", "response": {"error": "Target not found"}}}],
            },
        ]
        resp_fail_write, _ = _plan_dedup_targets(msgs_fail_write, msg_offset=0, label_unit="msg")
        self.assertNotIn((1, 0), resp_fail_write)

        # 4. Single-file fb_read_slices IS superseded after edit, while multi-file fb_read_slices is NOT
        msgs_single_slice = [
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "id": "s1",
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "frostbyte",
                                "ToolName": "fb_read_slices",
                                "Arguments": {"requests": [{"path": "src/one.py", "start_line": 1, "end_line": 50}]},
                            },
                        }
                    }
                ],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "s1", "name": "call_mcp_tool", "response": {"output": big_content}}}],
            },
            {
                "role": "model",
                "parts": [{"functionCall": {"id": "w1", "name": "edit_file", "args": {"Path": "src/one.py", "Target": "42", "Replacement": "99"}}}],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "w1", "name": "edit_file", "response": {"output": "ok"}}}],
            },
        ]
        resp_single_slice, _ = _plan_dedup_targets(msgs_single_slice, msg_offset=0, label_unit="msg")
        self.assertIn((1, 0), resp_single_slice)

        msgs_multi_slice = [
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "id": "s2",
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "frostbyte",
                                "ToolName": "fb_read_slices",
                                "Arguments": {
                                    "requests": [
                                        {"path": "src/one.py", "start_line": 1, "end_line": 50},
                                        {"path": "src/two.py", "start_line": 1, "end_line": 50},
                                    ]
                                },
                            },
                        }
                    }
                ],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "s2", "name": "call_mcp_tool", "response": {"output": big_content}}}],
            },
            {
                "role": "model",
                "parts": [{"functionCall": {"id": "w2", "name": "edit_file", "args": {"Path": "src/one.py", "Target": "42", "Replacement": "99"}}}],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"id": "w2", "name": "edit_file", "response": {"output": "ok"}}}],
            },
        ]
        resp_multi_slice, _ = _plan_dedup_targets(msgs_multi_slice, msg_offset=0, label_unit="msg")
        self.assertNotIn((1, 0), resp_multi_slice)

        # 5. _condense_call_args recurses into list-of-dict edit arrays (edit_file.Edits / fb_apply_edits.edits)
        long_target = "def alpha():\n" + ("    val = 1234567890\n" * 80)
        long_repl = "def alpha():\n" + ("    val = 9876543210\n" * 80)
        condensed_args, changed = _condense_call_args(
            {"Path": "src/big.py", "Edits": [{"Target": long_target, "Replacement": long_repl}]},
            budget=240,
            condense_fn=_default_condense,
            tier="all",
        )
        self.assertTrue(changed)
        self.assertLess(len(str(condensed_args["Edits"][0]["Replacement"])), len(long_repl))

    def test_snake_case_thought_signature_and_user_system_text_preserved(self) -> None:
        from frostbyte.tail_condenser import (
            _condense_call_args,
            _default_condense,
            _is_immutable_part,
            _summarize_part,
        )

        # 1. snake_case thought_signature on part or functionCall must be immutable
        signed_part = {
            "thought_signature": "sig-abc",
            "functionCall": {"name": "write_file", "args": {"Content": "x" * 2000}},
        }
        signed_fc_part = {
            "functionCall": {"name": "write_file", "thought_signature": "sig-def", "args": {"Content": "x" * 2000}},
        }
        self.assertTrue(_is_immutable_part(signed_part))
        self.assertTrue(_is_immutable_part(signed_fc_part))
        self.assertEqual(
            _summarize_part(signed_part, response_budget=200, text_threshold=200, condense_fn=_default_condense, call_arg_budget=100, call_arg_tier="all"),
            signed_part,
        )
        self.assertEqual(
            _summarize_part(signed_fc_part, response_budget=200, text_threshold=200, condense_fn=_default_condense, call_arg_budget=100, call_arg_tier="all"),
            signed_fc_part,
        )
        raw_obj = {"thought_signature": "sig-ghi", "Content": "x" * 2000}
        out_obj, changed = _condense_call_args(raw_obj, budget=100, condense_fn=_default_condense, tier="all")
        self.assertFalse(changed)
        self.assertEqual(out_obj, raw_obj)

        # 2. <USER_REQUEST> and <SYSTEM_MESSAGE> text parts must never be condensed by _summarize_part
        user_req = "<USER_REQUEST>\n" + ("keep this requirement verbatim\n" * 60) + "</USER_REQUEST>"
        sys_msg = "<SYSTEM_MESSAGE>\n" + ("important system status notice\n" * 60) + "</SYSTEM_MESSAGE>"
        plain_txt = "ordinary verbose output line\n" * 60
        self.assertEqual(
            _summarize_part({"text": user_req}, response_budget=200, text_threshold=200, condense_fn=_default_condense),
            {"text": user_req},
        )
        self.assertEqual(
            _summarize_part({"text": sys_msg}, response_budget=200, text_threshold=200, condense_fn=_default_condense),
            {"text": sys_msg},
        )
        condensed_plain = _summarize_part({"text": plain_txt}, response_budget=200, text_threshold=200, condense_fn=_default_condense)
        self.assertLess(len(condensed_plain["text"]), len(plain_txt))

    def test_presend_condense_preserves_stack_traces_partial_views_and_precision_listings(self) -> None:
        import base64

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=20,
                min_chars=240_000,
                presend_condense_min_chars=1_200,
                tail_read_dedup=False,
                model_condense_min_chars=0,
            )
            dotnet_trace = (
                "Unhandled exception. System.InvalidOperationException: Digitizer CRC mismatch\n"
                + "\n".join(
                    f"   at NSI.Digitizer.Module{i}.Run() in D:\\Repo\\Module{i}.cs:line {100 + i}"
                    for i in range(30)
                )
            )
            listing_out = "\n".join(f"DirectoryEntry_{i:03d}_SeismicModule" for i in range(70))
            b64_gci = base64.b64encode(b"Get-ChildItem -Directory -Name").decode("ascii")
            contents = [
                {"role": "user", "parts": [{"text": "Inspect errors and dirs"}]},
                {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"id": "c_err", "name": "run_command", "args": {"CommandLine": "dotnet run"}}},
                        {"functionCall": {"id": "c_dir", "name": "run_command", "args": {"CommandLine": f"frostbyte exec --b64 {b64_gci}"}}},
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": "c_err", "name": "run_command", "response": {"output": dotnet_trace}}},
                        {"functionResponse": {"id": "c_dir", "name": "run_command", "response": {"output": listing_out}}},
                    ],
                },
            ]
            res = rw.apply(contents)
            out_parts = res["contents"][2]["parts"]
            self.assertEqual(out_parts[0]["functionResponse"]["response"]["output"], dotnet_trace)
            self.assertEqual(out_parts[1]["functionResponse"]["response"]["output"], listing_out)

    def test_mitm_summary_attaches_truncated_fields_and_preserves_numbered_code_structure(self) -> None:
        from frostbyte.tail_condenser import _summarize_part, select_key_lines

        arch_payload = {
            "project": "Super-RTK",
            "entry_points": [{"name": f"ep_{i}", "file": f"src/mod_{i}.py", "line": i * 10} for i in range(20)],
            "hotspots": [{"name": f"hot_{i}", "fan_in": 30 - i, "file": f"src/core_{i}.py"} for i in range(10)],
        }
        arch_part = {
            "functionResponse": {
                "name": "get_architecture",
                "response": arch_payload,
            }
        }
        out_arch = _summarize_part(
            arch_part,
            text_threshold=400,
            response_budget=450,
            condense_fn=select_key_lines,
        )
        resp_arch = out_arch["functionResponse"]["response"]
        self.assertTrue(resp_arch["frostbyte_mitm_summary"])
        self.assertEqual(resp_arch.get("truncated"), "entry_points (20), hotspots (10)")
        self.assertIn("truncated: entry_points (20), hotspots (10)", resp_arch["output"])
        self.assertIn("jangan dijadikan bukti exhaustive", resp_arch["output"])
        self.assertLessEqual(len(resp_arch["output"]), 450)

        numbered_code = "Showing lines 10-55 of 200\n" + "\n".join(
            f"{10 + i}:     value_{i} = compute_step({i})" for i in range(45)
        )
        read_part = {
            "functionResponse": {
                "name": "read_file",
                "response": {"output": numbered_code},
            }
        }
        out_read = _summarize_part(
            read_part,
            text_threshold=400,
            response_budget=320,
            condense_fn=select_key_lines,
        )
        resp_read = out_read["functionResponse"]["response"]
        self.assertTrue(resp_read["frostbyte_mitm_summary"])
        self.assertNotIn("[×", resp_read["output"])
        self.assertIn("lines omitted]", resp_read["output"])
        self.assertIn("baca baris asli sebelum edit atau klaim pasti", resp_read["output"])

    def test_query_skeleton_partial_reads_never_poison_full_file_dedup(self) -> None:
        import json as _json
        from frostbyte.tail_condenser import (
            _extract_read_meta_from_response,
            _extract_read_range_from_args,
            _extract_single_slice_request,
            _is_non_verbatim_read_summary,
            _plan_dedup_targets,
        )

        # 1. query, skeleton, and bare fb_read_slices (defaults to 1:121) must NEVER emit bare ":"
        p_q, r_q = _extract_single_slice_request(
            {"requests": [{"path": "src/frostbyte/ast_member_guard.py", "query": "dataclass"}]}
        )
        self.assertEqual(p_q, "src/frostbyte/ast_member_guard.py")
        self.assertNotEqual(r_q, ":")
        self.assertIn("q=dataclass", r_q)

        p_sk, r_sk = _extract_single_slice_request(
            {"requests": [{"path": "src/frostbyte/ast_member_guard.py", "skeleton": True}]}
        )
        self.assertEqual(p_sk, "src/frostbyte/ast_member_guard.py")
        self.assertNotEqual(r_sk, ":")
        self.assertIn("skeleton=1", r_sk)

        p_bare, r_bare = _extract_single_slice_request({"requests": [{"path": "src/big.py"}]})
        self.assertEqual(p_bare, "src/big.py")
        self.assertEqual(r_bare, "1:121")

        # Long queries (>48 chars) with shared prefix must not collide
        long_a = "x" * 52 + "_alpha"
        long_b = "x" * 52 + "_beta"
        _, r_la = _extract_single_slice_request({"requests": [{"path": "src/big.py", "query": long_a}]})
        _, r_lb = _extract_single_slice_request({"requests": [{"path": "src/big.py", "query": long_b}]})
        self.assertNotEqual(r_la, r_lb)

        # get_code_snippet qualified_name and view_file ByteOffset must not emit ":"
        self.assertEqual(_extract_read_range_from_args({"qualified_name": "pkg/a.Foo"}), "qname=pkg/a.Foo")
        self.assertEqual(_extract_read_range_from_args({"ByteOffset": 4096, "ByteLimit": 4096}), "bytes:4096:4096")

        # _extract_read_meta_from_response parses fb_read_slices header and dict start/end
        _, meta_rng = _extract_read_meta_from_response({"output": "### src/big.py:1-121 (of 500)\n1: x = 1\n"})
        self.assertEqual(meta_rng, "1:121")
        _, dict_rng = _extract_read_meta_from_response({"file_path": "pkg/a.py", "start_line": 10, "end_line": 40})
        self.assertEqual(dict_rng, "10:40")

        # 2. Non-verbatim detection must work on BOTH plain text AND JSON-dumped dicts (escaped \\n)
        query_dict = {"output": "### a.py (query)\n[no lines matching query=\"don't\" in 400 lines]"}
        self.assertTrue(_is_non_verbatim_read_summary(query_dict, _json.dumps(query_dict)))
        skel_dict = {"output": "### a.py (skeleton)\n(no structural lines found in 1-50 of 50)"}
        self.assertTrue(_is_non_verbatim_read_summary(skel_dict, _json.dumps(skel_dict)))
        tb_stub = {
            "partial": True,
            "source_id": 7,
            "content": "[PARTIAL discovery: 9000 bytes archived verbatim; not complete evidence.]",
        }
        self.assertTrue(_is_non_verbatim_read_summary(tb_stub, _json.dumps(tb_stub)))
        self.assertTrue(_is_non_verbatim_read_summary({}, "[frostbyte: output capped at 8,192 B to prevent disk spill]"))
        self.assertTrue(_is_non_verbatim_read_summary({}, "[SKELETON — NAVIGATION ONLY; read exact lines]"))
        self.assertTrue(_is_non_verbatim_read_summary({}, "1: x = 1\n[PARTIAL: capped at 8,192 B]"))
        self.assertFalse(_is_non_verbatim_read_summary({}, "### a.py:1-5 (of 5)\n1: x = 1\n2: y = 2\n"))

        # 3. End-to-end PrefixRewriter.apply: bare fb_read_slices (1-121) MUST NOT dedup lines 200-350
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rw = PrefixRewriter(
                FrozenPrefixStore(tmp_path / "prefix.json"),
                min_messages=20,
                min_chars=240_000,
                presend_condense_min_chars=0,
                tail_read_dedup=True,
                model_condense_min_chars=0,
            )
            slice1 = "### src/big.py:1-121 (of 500)\n" + "\n".join(f"{i}: line_a_{i} = 'padding'" for i in range(1, 35))
            slice2 = "### src/big.py:200-350 (of 500)\n" + "\n".join(f"{i}: line_b_{i} = 'other_block'" for i in range(200, 235))
            contents_bare = [
                {"role": "user", "parts": [{"text": "Inspect big.py"}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "s1",
                                "name": "call_mcp_tool",
                                "args": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": {"requests": [{"path": "src/big.py"}]}},
                            }
                        }
                    ],
                },
                {"role": "user", "parts": [{"functionResponse": {"id": "s1", "name": "call_mcp_tool", "response": {"output": slice1}}}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "s2",
                                "name": "call_mcp_tool",
                                "args": {
                                    "ServerName": "frostbyte",
                                    "ToolName": "fb_read_slices",
                                    "Arguments": {"requests": [{"path": "src/big.py", "start_line": 200, "end_line": 350}]},
                                },
                            }
                        }
                    ],
                },
                {"role": "user", "parts": [{"functionResponse": {"id": "s2", "name": "call_mcp_tool", "response": {"output": slice2}}}]},
            ]
            res_bare = rw.apply(contents_bare)
            self.assertEqual(res_bare["contents"][4]["parts"][0]["functionResponse"]["response"]["output"], slice2)

            # 4. End-to-end: turn_budget [PARTIAL discovery:] stub MUST NOT dedup subsequent verbatim read_file
            tb_resp = {
                "partial": True,
                "source_id": 11,
                "original_bytes": 9500,
                "content": (
                    "[PARTIAL discovery: 9500 bytes archived verbatim; not complete evidence. "
                    "source_id=11. Use fb_search(source_id=11, queries=[\"<needed>\"]) then fb_read_slices "
                    "with source_id and exact line range. Retrieve omitted evidence before editing or exhaustive claims.]"
                    + " " * 180
                ),
            }
            full_verbatim = "\n".join(f"line_{i} = {i}  # complete verbatim body" for i in range(40))
            contents_tb = [
                {"role": "user", "parts": [{"text": "Read full file"}]},
                {"role": "model", "parts": [{"functionCall": {"id": "t1", "name": "read_file", "args": {"Path": "src/tb.py"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "t1", "name": "read_file", "response": tb_resp}}]},
                {"role": "model", "parts": [{"functionCall": {"id": "t2", "name": "read_file", "args": {"Path": "src/tb.py"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "t2", "name": "read_file", "response": {"output": full_verbatim}}}]},
            ]
            res_tb = rw.apply(contents_tb)
            self.assertEqual(res_tb["contents"][4]["parts"][0]["functionResponse"]["response"]["output"], full_verbatim)

            # 5. End-to-end: full read_file MUST NOT dedup subsequent cross-file fb_read_slices(..., bundle=True)
            bundle_out = "### src/a.py::fn\n10: def fn(): pass\n\n#### Context Bundle\nCallers: src/other.py:42\n" + "c" * 420
            contents_bundle = [
                {"role": "user", "parts": [{"text": "Read then bundle"}]},
                {"role": "model", "parts": [{"functionCall": {"id": "b1", "name": "read_file", "args": {"Path": "src/a.py"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "b1", "name": "read_file", "response": {"output": full_verbatim}}}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "b2",
                                "name": "call_mcp_tool",
                                "args": {
                                    "ServerName": "frostbyte",
                                    "ToolName": "fb_read_slices",
                                    "Arguments": {"requests": [{"path": "src/a.py", "symbol": "fn", "bundle": True}]},
                                },
                            }
                        }
                    ],
                },
                {"role": "user", "parts": [{"functionResponse": {"id": "b2", "name": "call_mcp_tool", "response": {"output": bundle_out}}}]},
            ]
            res_bundle = rw.apply(contents_bundle)
            self.assertEqual(res_bundle["contents"][4]["parts"][0]["functionResponse"]["response"]["output"], bundle_out)

            # 6. End-to-end: get_code_snippet(qualified_name=...) MUST NOT poison seen_full for another symbol in same file
            snip_a = {"file_path": "pkg/mod.py", "source": "def foo():\n" + "    x = 1\n" * 40}
            snip_b = {"file_path": "pkg/mod.py", "source": "def bar():\n" + "    y = 2\n" * 40}
            contents_snip = [
                {"role": "user", "parts": [{"text": "Read two snippets"}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "g1",
                                "name": "call_mcp_tool",
                                "args": {"ServerName": "codebase-memory-mcp", "ToolName": "get_code_snippet", "Arguments": {"qualified_name": "pkg/mod.foo"}},
                            }
                        }
                    ],
                },
                {"role": "user", "parts": [{"functionResponse": {"id": "g1", "name": "call_mcp_tool", "response": snip_a}}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "g2",
                                "name": "call_mcp_tool",
                                "args": {"ServerName": "codebase-memory-mcp", "ToolName": "get_code_snippet", "Arguments": {"qualified_name": "pkg/mod.bar"}},
                            }
                        }
                    ],
                },
                {"role": "user", "parts": [{"functionResponse": {"id": "g2", "name": "call_mcp_tool", "response": snip_b}}]},
            ]
            res_snip = rw.apply(contents_snip)
            self.assertEqual(res_snip["contents"][4]["parts"][0]["functionResponse"]["response"], snip_b)

            # 7. ID-less call_mcp_tool write (fb_apply_edits) interleaved with ID-less read MUST NOT desync queue
            contents_noid = [
                {"role": "user", "parts": [{"text": "Edit then read twice without call ids"}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "name": "call_mcp_tool",
                                "args": {
                                    "ServerName": "frostbyte",
                                    "ToolName": "fb_apply_edits",
                                    "Arguments": {"edits": [{"path": "src/other.py", "target": "a", "replacement": "b"}]},
                                },
                            }
                        },
                        {
                            "functionCall": {
                                "name": "call_mcp_tool",
                                "args": {
                                    "ServerName": "frostbyte",
                                    "ToolName": "fb_read_slices",
                                    "Arguments": {"requests": [{"path": "src/big.py", "start_line": 1, "end_line": 50}]},
                                },
                            }
                        },
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"name": "call_mcp_tool", "response": {"output": "edited src/other.py ok " + "z" * 400}}},
                        {"functionResponse": {"name": "call_mcp_tool", "response": {"output": slice1}}},
                    ],
                },
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "name": "call_mcp_tool",
                                "args": {
                                    "ServerName": "frostbyte",
                                    "ToolName": "fb_read_slices",
                                    "Arguments": {"requests": [{"path": "src/big.py", "start_line": 200, "end_line": 350}]},
                                },
                            }
                        }
                    ],
                },
                {"role": "user", "parts": [{"functionResponse": {"name": "call_mcp_tool", "response": {"output": slice2}}}]},
            ]
            res_noid = rw.apply(contents_noid)
            self.assertEqual(res_noid["contents"][4]["parts"][0]["functionResponse"]["response"]["output"], slice2)

        # 8. _plan_dedup_targets (backward dedup) must also keep bundle=True and bare fb_read_slices distinct
        resp_targets, _ = _plan_dedup_targets(contents_bare)
        self.assertNotIn((2, 0), resp_targets)
        resp_targets_b, _ = _plan_dedup_targets(contents_bundle)
        self.assertNotIn((4, 0), resp_targets_b)

        # 9. Small file confirmed complete (1-N of N) DOES promote to seen_full and dedup later sub-range
        with tempfile.TemporaryDirectory() as tmp2:
            rw_small = PrefixRewriter(
                FrozenPrefixStore(Path(tmp2) / "prefix.json"),
                min_messages=20,
                min_chars=240_000,
                presend_condense_min_chars=0,
                tail_read_dedup=True,
                model_condense_min_chars=0,
            )
            small_full = "### src/small.py:1-40 (of 40)\n" + "\n".join(f"{i}: val_{i} = 'small_file_line'" for i in range(1, 41))
            small_sub = "### src/small.py:10-30 (of 40)\n" + "\n".join(f"{i}: val_{i} = 'small_file_line'" for i in range(10, 31))
            contents_small = [
                {"role": "user", "parts": [{"text": "Read small file"}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "sm1",
                                "name": "call_mcp_tool",
                                "args": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": {"requests": [{"path": "src/small.py"}]}},
                            }
                        }
                    ],
                },
                {"role": "user", "parts": [{"functionResponse": {"id": "sm1", "name": "call_mcp_tool", "response": {"output": small_full}}}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "sm2",
                                "name": "call_mcp_tool",
                                "args": {
                                    "ServerName": "frostbyte",
                                    "ToolName": "fb_read_slices",
                                    "Arguments": {"requests": [{"path": "src/small.py", "start_line": 10, "end_line": 30}]},
                                },
                            }
                        }
                    ],
                },
                {"role": "user", "parts": [{"functionResponse": {"id": "sm2", "name": "call_mcp_tool", "response": {"output": small_sub}}}]},
            ]
            res_small = rw_small.apply(contents_small)
            self.assertIn("[deduped:", res_small["contents"][4]["parts"][0]["functionResponse"]["response"]["output"])

    def test_safe_fb_read_slices_subrange_multifile_and_mode_dedup(self) -> None:
        def _mk_call(cid: str, reqs: list[dict[str, Any]]) -> dict[str, Any]:
            return {
                "role": "model",
                "parts": [{
                    "functionCall": {
                        "id": cid,
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": {"requests": reqs}},
                    }
                }],
            }

        def _mk_resp(cid: str, text: str) -> dict[str, Any]:
            return {"role": "user", "parts": [{"functionResponse": {"id": cid, "name": "call_mcp_tool", "response": {"output": text}}}]}

        def _mk_edit(cid: str, path: str) -> list[dict[str, Any]]:
            return [
                {
                    "role": "model",
                    "parts": [{
                        "functionCall": {
                            "id": cid,
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "frostbyte",
                                "ToolName": "fb_apply_edits",
                                "Arguments": {"edits": [{"path": path, "target": "old", "replacement": "new"}]},
                            },
                        }
                    }],
                },
                {"role": "user", "parts": [{"functionResponse": {"id": cid, "name": "call_mcp_tool", "response": {"output": f"Applied 1 edit to {path}"}}}]},
            ]

        big_1_200 = "### src/big.py:1-200 (of 500)\n" + "\n".join(f"{i}: line_{i} = 'big_body'" for i in range(1, 201))
        big_80_140 = "### src/big.py:80-140 (of 500)\n" + "\n".join(f"{i}: line_{i} = 'big_body'" for i in range(80, 141))
        big_180_260 = "### src/big.py:180-260 (of 500)\n" + "\n".join(f"{i}: line_{i} = 'big_body'" for i in range(180, 261))

        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "p1.json"),
                min_messages=30,
                min_chars=240_000,
                presend_condense_min_chars=0,
                tail_read_dedup=True,
                model_condense_min_chars=0,
            )
            # 1 & 2: Sub-range containment + partial overlap safety + write invalidation
            contents_sub = [
                {"role": "user", "parts": [{"text": "Inspect big.py"}]},
                _mk_call("c1", [{"path": "src/big.py", "start_line": 1, "end_line": 200}]),
                _mk_resp("c1", big_1_200),
                _mk_call("c2", [{"path": "src/big.py", "start_line": 80, "end_line": 140}]),
                _mk_resp("c2", big_80_140),
                _mk_call("c3", [{"path": "src/big.py", "start_line": 180, "end_line": 260}]),
                _mk_resp("c3", big_180_260),
                *_mk_edit("e1", "src/big.py"),
                _mk_call("c4", [{"path": "src/big.py", "start_line": 80, "end_line": 140}]),
                _mk_resp("c4", big_80_140),
            ]
            res = rw.apply(contents_sub)
            self.assertIn("[deduped:", res["contents"][4]["parts"][0]["functionResponse"]["response"]["output"])
            self.assertEqual(res["contents"][6]["parts"][0]["functionResponse"]["response"]["output"], big_180_260)
            self.assertEqual(res["contents"][10]["parts"][0]["functionResponse"]["response"]["output"], big_80_140)

            # 3 & 4: Multi-file batch extraction, all-covered dedup, partial-section safety, write invalidation
            rw2 = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "p2.json"),
                min_messages=30,
                min_chars=240_000,
                presend_condense_min_chars=0,
                tail_read_dedup=True,
                model_condense_min_chars=0,
            )
            a_full = "### src/a.py:1-30 (of 30)\n" + "\n".join(f"{i}: a_{i} = 'alpha_val'" for i in range(1, 31))
            b_slice = "### src/b.py:10-90 (of 200)\n" + "\n".join(f"{i}: b_{i} = 'beta_val'" for i in range(10, 91))
            cut_part = "### src/cut.py:1-120 (of 300)\n" + "\n".join(f"{i}: c_{i} = 'cut'" for i in range(1, 30)) + "\n[PARTIAL: capped at 1,200 B]"
            a_sub = "### src/a.py:5-25 (of 30)\n" + "\n".join(f"{i}: a_{i} = 'alpha_val'" for i in range(5, 26))
            b_sub = "### src/b.py:20-60 (of 200)\n" + "\n".join(f"{i}: b_{i} = 'beta_val'" for i in range(20, 61))
            cut_sub = "### src/cut.py:10-40 (of 300)\n" + "\n".join(f"{i}: c_{i} = 'cut_full_body'" for i in range(10, 41))
            c_new = "### src/c.py:1-30 (of 30)\n" + "\n".join(f"{i}: z_{i} = 'gamma_val'" for i in range(1, 31))
            contents_multi = [
                {"role": "user", "parts": [{"text": "Batch read"}]},
                _mk_call("m1", [
                    {"path": "src/a.py", "start_line": 1, "end_line": 30},
                    {"path": "src/b.py", "start_line": 10, "end_line": 90},
                    {"path": "src/cut.py", "start_line": 1, "end_line": 120},
                ]),
                _mk_resp("m1", f"{a_full}\n{b_slice}\n{cut_part}"),
                _mk_call("m2", [{"path": "src/a.py", "start_line": 5, "end_line": 25}]),
                _mk_resp("m2", a_sub),
                _mk_call("m3", [
                    {"path": "src/b.py", "start_line": 20, "end_line": 60},
                    {"path": "src/a.py", "start_line": 5, "end_line": 25},
                ]),
                _mk_resp("m3", f"{b_sub}\n{a_sub}"),
                _mk_call("m4", [
                    {"path": "src/b.py", "start_line": 20, "end_line": 60},
                    {"path": "src/c.py", "start_line": 1, "end_line": 30},
                ]),
                _mk_resp("m4", f"{b_sub}\n{c_new}"),
                _mk_call("m5", [{"path": "src/cut.py", "start_line": 10, "end_line": 40}]),
                _mk_resp("m5", cut_sub),
                *_mk_edit("e2", "src/a.py"),
                _mk_call("m6", [{"path": "src/a.py", "start_line": 5, "end_line": 25}]),
                _mk_resp("m6", a_sub),
            ]
            res2 = rw2.apply(contents_multi)
            self.assertIn("[deduped:", res2["contents"][4]["parts"][0]["functionResponse"]["response"]["output"])
            self.assertIn("[deduped:", res2["contents"][6]["parts"][0]["functionResponse"]["response"]["output"])
            self.assertEqual(res2["contents"][8]["parts"][0]["functionResponse"]["response"]["output"], f"{b_sub}\n{c_new}")
            self.assertEqual(res2["contents"][10]["parts"][0]["functionResponse"]["response"]["output"], cut_sub)
            self.assertEqual(res2["contents"][14]["parts"][0]["functionResponse"]["response"]["output"], a_sub)

            # 5: Complete skeleton=True dedups identical skeleton=True (not verbatim!), partial skeleton=True never anchors
            rw3 = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "p3.json"),
                min_messages=30,
                min_chars=240_000,
                presend_condense_min_chars=0,
                tail_read_dedup=True,
                model_condense_min_chars=0,
            )
            skel_ok = "### src/mod.py (skeleton)\n[SKELETON — NAVIGATION ONLY]\n" + "\n".join(f"L{i}: def f{i}(): ..." for i in range(1, 35))
            skel_ok_2 = skel_ok + "\n# minor trailing note"
            raw_mod = "### src/mod.py:1-60 (of 60)\n" + "\n".join(f"{i}: def f{i}(): return {i}" for i in range(1, 61))
            skel_part = "### src/p.py (skeleton)\n[SKELETON — NAVIGATION ONLY]\n" + "\n".join(f"L{i}: def p{i}(): ..." for i in range(1, 25)) + "\n[PARTIAL: capped at 900 B]"
            skel_part_full = "### src/p.py (skeleton)\n[SKELETON — NAVIGATION ONLY]\n" + "\n".join(f"L{i}: def p{i}(): ..." for i in range(1, 45))
            contents_mode = [
                {"role": "user", "parts": [{"text": "Skeleton check"}]},
                _mk_call("s1", [{"path": "src/mod.py", "skeleton": True}]),
                _mk_resp("s1", skel_ok),
                _mk_call("s2", [{"path": "src/mod.py", "skeleton": True}]),
                _mk_resp("s2", skel_ok_2),
                _mk_call("s3", [{"path": "src/mod.py", "start_line": 1, "end_line": 60}]),
                _mk_resp("s3", raw_mod),
                _mk_call("s4", [{"path": "src/p.py", "skeleton": True}]),
                _mk_resp("s4", skel_part),
                _mk_call("s5", [{"path": "src/p.py", "skeleton": True}]),
                _mk_resp("s5", skel_part_full),
            ]
            res3 = rw3.apply(contents_mode)
            self.assertIn("[deduped:", res3["contents"][4]["parts"][0]["functionResponse"]["response"]["output"])
            self.assertEqual(res3["contents"][6]["parts"][0]["functionResponse"]["response"]["output"], raw_mod)
            self.assertEqual(res3["contents"][10]["parts"][0]["functionResponse"]["response"]["output"], skel_part_full)

        # 6: Backward _plan_dedup_targets also dedups sub-ranges superseded by later broader read
        from frostbyte.tail_condenser import _plan_dedup_targets

        back_msgs = [
            _mk_call("b1", [{"path": "src/big.py", "start_line": 80, "end_line": 140}]),
            _mk_resp("b1", big_80_140),
            _mk_call("b2", [{"path": "src/big.py", "start_line": 1, "end_line": 200}]),
            _mk_resp("b2", big_1_200),
        ]
        targets, _ = _plan_dedup_targets(back_msgs)
        self.assertIn((1, 0), targets)


if __name__ == "__main__":
    unittest.main()
