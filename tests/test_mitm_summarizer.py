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
    condense_checkpoint_contents,
    condense_helper_contents,
    is_fresh_user_text_turn,
    measure_contents_breakdown,
    measure_reread_rate,
    minify_static_context,
    minify_system_instruction,
    minify_tools,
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
            rw_default = self._rewriter(tmp, min_messages=3, tail_keep=2)
            medium = "\n".join(f"line {i}: " + "x" * 40 for i in range(200))
            huge = "\n".join(f"line {i}: " + "x" * 40 for i in range(500)) + "\nAssertionError: fail"
            hist_med = [
                {"role": "user", "parts": [{"text": "Run"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "t"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": medium}}}]},
                {"role": "model", "parts": [{"text": "Next"}]},
            ]
            r_med = rw_default.apply(hist_med)
            self.assertFalse(r_med.get("tail_rewritten"))
            self.assertEqual(r_med["contents"][2]["parts"][0]["functionResponse"]["response"]["output"], medium)

            hist_huge = [
                {"role": "user", "parts": [{"text": "Run"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "t"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": huge}}}]},
                {"role": "model", "parts": [{"text": "Next"}]},
            ]
            r_huge = rw_default.apply(hist_huge)
            self.assertTrue(r_huge.get("tail_rewritten"))
            self.assertLess(len(r_huge["contents"][2]["parts"][0]["functionResponse"]["response"]["output"]), len(huge))

            rw_off = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "frozen_off.json"),
                min_messages=3,
                tail_keep=2,
                tail_eager_min_chars=0,
            )
            r_off = rw_off.apply(hist_huge)
            self.assertFalse(r_off.get("tail_rewritten"))
            self.assertEqual(r_off["contents"][2]["parts"][0]["functionResponse"]["response"]["output"], huge)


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

        # Tier='all': condenses Target & Replacement with semantic anchor as well
        out_all, _, _ = summarize_segment(seg, call_arg_budget=260, call_arg_tier="all")
        fc_edit_all = out_all[0]["parts"][1]["functionCall"]
        self.assertIn("[frostbyte: condensed path=app.py", fc_edit_all["args"]["Target"])
        self.assertLessEqual(len(fc_edit_all["args"]["Target"]), 400)
        self.assertLessEqual(len(fc_edit_all["args"]["Replacement"]), 400)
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
            big_noise = "\n".join(f"log line {k}: compiling step_module" for k in range(600)) + "\nAssertionError: boom"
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
            )
            h1 = self._long_signed_history(3) + [{"role": "user", "parts": [{"text": "turn A"}]}]  # 19 msgs
            r_a = rw.apply(
                h1,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfgA",
                compact_min_messages=12,
                compact_min_chars=999_999,
            )
            self.assertTrue(r_a["compacted"])
            self.assertEqual(r_a["compact_boundary"], 18)

            # Mid-tool-loop config hash drift safely falls back without corrupting active tool loop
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
                compact_min_chars=999_999,
            )
            self.assertFalse(r_drift["compacted"])

            # Advancing >= compact_min_messages past Epoch 1 on a fresh user text turn triggers Epoch 2
            h2 = mid_drift + [
                {"role": "model", "parts": [{"text": "done pwd"}]},
            ] + self._long_signed_history(2) + [{"role": "user", "parts": [{"text": "turn B"}]}]
            r_epoch2 = rw.apply(
                h2,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfgA",
                compact_min_messages=12,
                compact_min_chars=999_999,
            )
            self.assertTrue(r_epoch2["compacted"])
            self.assertTrue(r_epoch2["compact_extended"])
            self.assertGreater(r_epoch2["compact_boundary"], 18)

    def test_llm_compaction_prompt_and_pair_helpers(self) -> None:
        seg = self._long_signed_history(2)
        prompt = build_llm_compaction_prompt(seg, budget=2_000)
        self.assertIn("Extracted Signals", prompt)
        self.assertIn("Conversation Excerpts", prompt)
        pair, stats = build_llm_compaction_pair("Narrative summary of state.", seg, budget=2_000)
        self.assertEqual([m["role"] for m in pair], ["user", "model"])
        self.assertIn("[FROSTBYTE_AUTO_COMPACT format=v2.1 mode=llm", pair[0]["parts"][0]["text"])
        self.assertIn("Narrative summary of state.", pair[0]["parts"][0]["text"])
        self.assertGreater(stats["raw_chars"], stats["out_chars"])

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
        self.assertLessEqual(len(out_m[0]["parts"][0]["text"].encode("utf-8")), 3_000)

    def test_historical_unsigned_thought_prose_pruned_while_signed_and_tail_preserved(self) -> None:
        long_thought = "Internal step-by-step reasoning... " * 200
        signed_thought = "Signed reasoning... " * 20
        msgs = [
            {"role": "user", "parts": [{"text": "Initial task"}]},
            {
                "role": "model",
                "parts": [
                    {"thought": True, "text": long_thought},
                    {"thought": True, "text": signed_thought, "thoughtSignature": "sig_keep"},
                    {"text": "Done step 1."},
                ],
            },
        ]
        # Outside tail window (summarize_segment): unsigned thought text pruned, signed kept verbatim
        out_msgs, raw_c, out_c = summarize_segment(msgs)
        self.assertLess(out_c, raw_c)
        model_parts = out_msgs[1]["parts"]
        self.assertEqual(model_parts[0], {"thought": True, "text": ""})
        self.assertEqual(model_parts[1], {"thought": True, "text": signed_thought, "thoughtSignature": "sig_keep"})
        self.assertEqual(model_parts[2], {"text": "Done step 1."})

        # Inside tail window (PrefixRewriter keeps active tail unsigned thought prose intact)
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(FrozenPrefixStore(Path(tmp) / "p.json"), min_messages=4, tail_keep=2, min_chars=1_000)
            tail_hist = [
                {"role": "user", "parts": [{"text": "u0"}]},
                {"role": "model", "parts": [{"thought": True, "text": long_thought}, {"text": "m0 " + "a" * 3000}]},
                {"role": "user", "parts": [{"text": "u1 " + "b" * 12_000}]},
                {"role": "model", "parts": [{"thought": True, "text": long_thought}, {"text": "tail answer"}]},
            ]
            res = rw.apply(tail_hist)
            self.assertEqual(res["contents"][1]["parts"][0]["text"], "")
            self.assertEqual(res["contents"][-1]["parts"][0]["text"], long_thought)

    def test_minify_static_context_determinism_and_schema_safety(self) -> None:
        wrapper = {
            "systemInstruction": {
                "role": "user",
                "parts": [{"text": "Rule 1   \n\n\n\n  Rule 2\t \r\n\r\n\r\nRule 3   "}],
            },
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "read_file",
                            "description": "Read a file from disk.   \n\n\n\nReturns lines.  ",
                            "parameters": {
                                "$comment": "internal note",
                                "type": "object",
                                "properties": {
                                    "file_path": {
                                        "type": "string",
                                        "title": "File Path",
                                        "description": "Absolute   path\n\n   to read.",
                                    },
                                    "empty_desc": {
                                        "type": "integer",
                                        "description": "   \n  ",
                                    },
                                },
                                "required": ["file_path"],
                            },
                        }
                    ]
                }
            ],
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        }
        res1 = minify_static_context(wrapper, min_savings_chars=0)
        self.assertTrue(res1["minified"])
        snap1 = json.dumps(wrapper, sort_keys=True)
        # Re-running is idempotent and byte-identical (cache stability)
        res2 = minify_static_context(wrapper, min_savings_chars=0)
        self.assertFalse(res2["minified"])
        self.assertEqual(json.dumps(wrapper, sort_keys=True), snap1)
        self.assertEqual(wrapper["systemInstruction"]["parts"][0]["text"], "Rule 1\n\n  Rule 2\n\nRule 3")
        decl = wrapper["tools"][0]["functionDeclarations"][0]
        self.assertEqual(decl["description"], "Read a file from disk.\n\nReturns lines.")
        props = decl["parameters"]["properties"]
        self.assertNotIn("$comment", decl["parameters"])
        self.assertNotIn("title", props["file_path"])
        self.assertEqual(props["file_path"]["description"], "Absolute path to read.")
        self.assertNotIn("description", props["empty_desc"])
        self.assertEqual(decl["parameters"]["required"], ["file_path"])

    def test_strip_non_fc_signatures_in_prefix_keeps_fc_and_tail_sigs(self) -> None:
        non_fc_sig = "S" * 5000
        fc_sig = "F" * 4000
        tail_sig = "T" * 3000
        hist = [
            {"role": "user", "parts": [{"text": "Start task"}]},
            {
                "role": "model",
                "parts": [
                    {"thought": True, "text": "thinking", "thoughtSignature": non_fc_sig},
                    {"functionCall": {"name": "read_file", "args": {"file_path": "/a.py"}}, "thoughtSignature": fc_sig},
                ],
            },
            {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "x" * 2000}}}]},
            {
                "role": "model",
                "parts": [
                    {"text": "Summary answer", "thoughtSignature": non_fc_sig},
                    {"thoughtSignature": non_fc_sig},
                ],
            },
            {"role": "user", "parts": [{"text": "Next question"}]},
            {"role": "model", "parts": [{"text": "Tail reply", "thoughtSignature": tail_sig}]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "p.json"),
                min_messages=4,
                tail_keep=2,
                min_chars=1_000,
                min_rewrite_savings_chars=0,
            )
            res = rw.apply(hist)
            self.assertFalse(res.get("skipped"))
            self.assertGreaterEqual(res["non_fc_sigs_stripped"], 3)
            out = res["contents"]
            # Frozen prefix keeps FC signature intact, strips non-FC signatures & omits empty sig-only shell
            self.assertNotIn("thoughtSignature", out[1]["parts"][0])
            self.assertEqual(out[1]["parts"][1].get("thoughtSignature"), fc_sig)
            self.assertEqual(len(out[3]["parts"]), 1)
            self.assertEqual(out[3]["parts"][0], {"text": "Summary answer"})
            # Active tail preserves non-FC signature verbatim
            self.assertEqual(out[-1]["parts"][0].get("thoughtSignature"), tail_sig)

    def test_signature_budget_triggers_auto_compact_and_mid_loop_bypass(self) -> None:
        sig_chunk = "A" * 6_000
        hist = [{"role": "user", "parts": [{"text": "Initial prompt"}]}]
        for i in range(6):
            hist.append(
                {
                    "role": "model",
                    "parts": [{"functionCall": {"name": "read_file", "args": {"file_path": f"/f{i}.py"}}, "thoughtSignature": sig_chunk}],
                }
            )
            hist.append(
                {
                    "role": "user",
                    "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "x" * 2_000}}}],
                }
            )
            hist.append({"role": "model", "parts": [{"text": f"step {i}"}]})
        # Fresh user turn after 19 messages (< compact_min_messages=100, < compact_min_chars=500_000)
        # Total sig chars = 36_000 >= compact_min_sig_chars=20_000 -> compaction triggers!
        hist_fresh = [*hist, {"role": "user", "parts": [{"text": "Continue next phase"}]}]
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "p.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "c.json"),
                tail_keep=2,
                min_messages=4,
            )
            res = rw.apply(
                hist_fresh,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=100,
                compact_min_chars=500_000,
                compact_min_sig_chars=20_000,
            )
            self.assertTrue(res["compacted"])
            self.assertTrue(res["compact_fresh"])

        # Mid-tool-loop: ends with functionResponse (cannot compact), so prefix rewrite stays deferred
        # when sig_chars < 1.5 * compact_min_sig_chars, and activates once sig_chars >= 1.5 * compact_min_sig_chars.
        hist_loop = [
            *hist,
            {"role": "model", "parts": [{"thought": True, "text": "reasoning", "thoughtSignature": "B" * 2_000}, {"functionCall": {"name": "read_file", "args": {"file_path": "/last.py"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "x" * 2_000}}}]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(
                FrozenPrefixStore(Path(tmp) / "p.json"),
                compact_store=FrozenPrefixStore(Path(tmp) / "c.json"),
                tail_keep=2,
                min_messages=4,
                min_chars=1_000,
                min_rewrite_savings_chars=0,
            )
            res_deferred = rw.apply(
                hist_loop,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=100,
                compact_min_chars=500_000,
                compact_min_sig_chars=30_000,  # 36_000 < 45_000 -> deferred
            )
            self.assertFalse(res_deferred["compacted"])
            self.assertTrue(res_deferred.get("skipped"))

            res_bypass = rw.apply(
                hist_loop,
                auto_compact=True,
                model="gemini-4-neon",
                context_config_hash="cfg",
                compact_min_messages=100,
                compact_min_chars=500_000,
                compact_min_sig_chars=20_000,  # 36_000 >= 30_000 -> prefix rewrite activates
            )
            self.assertFalse(res_bypass["compacted"])
            self.assertFalse(res_bypass.get("skipped"))
            self.assertTrue(res_bypass["fresh"])

    def test_condense_checkpoint_contents_compresses_history_and_keeps_prompt(self) -> None:
        checkpoint_prompt = (
            "You have been working on the task described above but have not yet completed it.\n"
            "Write a continuation summary.\n"
            "Wrap your response in <summary></summary> tags."
        )
        small = [
            {"role": "user", "parts": [{"text": "short"}]},
            {"role": "user", "parts": [{"text": checkpoint_prompt}]},
        ]
        out_s, raw_s, outc_s = condense_checkpoint_contents(small)
        self.assertEqual((out_s, raw_s, outc_s), (small, 0, 0))

        big_output = "\n".join(f"line {i}: telemetry data " + ("z" * 80) for i in range(250))
        msgs = [
            {"role": "user", "parts": [{"text": "Investigate token waste"}]},
            {
                "role": "model",
                "parts": [
                    {"thought": True, "text": "Internal draft reasoning " * 120, "thoughtSignature": "NON_FC_SIG_1" * 40},
                    {"functionCall": {"name": "read_file", "args": {"Path": "/app/main.py"}}, "thoughtSignature": "FC_SIG_KEEP"},
                ],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"name": "read_file", "response": {"output": big_output}}}],
            },
            {
                "role": "model",
                "parts": [{"text": "Done inspecting.\n" + ("details " * 400), "thoughtSignature": "NON_FC_SIG_2" * 30}],
            },
            {
                "role": "user",
                "parts": [{"text": checkpoint_prompt, "thoughtSignature": "NON_FC_LAST"}],
            },
        ]
        out_msgs, raw_c, out_c = condense_checkpoint_contents(msgs)
        self.assertGreater(raw_c, out_c * 2)
        # Checkpoint instruction preserved verbatim and non-FC signature stripped
        self.assertEqual(out_msgs[-1], {"role": "user", "parts": [{"text": checkpoint_prompt}]})
        # FC signature kept on functionCall part, non-FC signatures & thought text pruned
        model_parts = out_msgs[1]["parts"]
        self.assertEqual(model_parts[0], {"thought": True, "text": ""})
        self.assertEqual(model_parts[1]["thoughtSignature"], "FC_SIG_KEEP")
        # Verbose functionResponse condensed
        resp_out = out_msgs[2]["parts"][0]["functionResponse"]["response"]["output"]
        self.assertLess(len(resp_out), 2_000)

    def test_condense_checkpoint_contents_single_turn_preserves_prompt_part(self) -> None:
        checkpoint_prompt = "You have been working on the task described above.\nWrite a continuation summary."
        single = [
            {
                "role": "user",
                "parts": [
                    {"text": "Conversation log:\n" + ("log line item\n" * 400)},
                    {"text": checkpoint_prompt},
                ],
            }
        ]
        out_msgs, raw_c, out_c = condense_checkpoint_contents(single)
        self.assertGreater(raw_c, out_c)
        self.assertEqual(out_msgs[0]["parts"][1]["text"], checkpoint_prompt)

    def test_condense_checkpoint_contents_condenses_signed_fc_and_read_responses(self) -> None:
        checkpoint_prompt = "You have been working on the task described above. Write a continuation summary."
        msgs = [
            {
                "role": "user",
                "parts": [
                    {"text": "read this", "thoughtSignature": "sig-non-fc"},
                    {
                        "functionCall": {
                            "name": "write_file",
                            "args": {"TargetFile": "a.py", "CodeContent": "x = 1\n" * 200},
                        },
                        "thoughtSignature": "sig-fc-keep",
                    },
                ],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": "read_file",
                            "response": {"output": "\n".join(f"{i}: line {i} payload" for i in range(120))},
                        }
                    }
                ],
            },
            {"role": "user", "parts": [{"text": checkpoint_prompt}]},
        ]
        out_msgs, raw_c, out_c = condense_checkpoint_contents(msgs)
        self.assertGreater(raw_c, out_c)
        fc_part = out_msgs[0]["parts"][1]
        self.assertEqual(fc_part["thoughtSignature"], "sig-fc-keep")
        self.assertNotIn("thoughtSignature", out_msgs[0]["parts"][0])
        self.assertLess(len(json.dumps(fc_part["functionCall"]["args"])), 450)
        fr_resp = out_msgs[1]["parts"][0]["functionResponse"]["response"]
        self.assertTrue(fr_resp.get("frostbyte_mitm_summary"))
        self.assertLessEqual(len(fr_resp["output"]), 350)
        self.assertEqual(out_msgs[-1]["parts"][0]["text"], checkpoint_prompt)


if __name__ == "__main__":
    unittest.main()
