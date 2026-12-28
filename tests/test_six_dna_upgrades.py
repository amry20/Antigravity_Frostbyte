"""Comprehensive unit tests for all 6 FrostByte DNA adoption upgrades."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from frostbyte.condenser import condense
from frostbyte.config import Config
from frostbyte.context_store import ContextStore
from frostbyte.hook import (
    get_dirty_untested_files,
    handle_post_tool_use,
    process_hook_payload,
)
from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter
from frostbyte.ponytail_tools import (
    detect_breaking_signature_changes,
    detect_risky_edit_needs_test,
)


class TestItem1ContextStoreTrigramFuzzy(unittest.TestCase):
    def test_trigram_substring_and_path_matching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            store.index_text(
                "audit.log",
                "Function detect_breaking_signature_changes lives in src/frostbyte/ponytail_tools.py\n"
                "Telemetry saved at AppData/Local/frostbyte/mitm/usage.jsonl\n",
            )
            hits_sub = store.search("breaking_sig")
            self.assertTrue(hits_sub, "Trigram search should match mid-symbol substring")
            self.assertIn("detect_breaking_signature_changes", hits_sub[0].body)

            hits_path = store.search("mitm/usage")
            self.assertTrue(hits_path, "Trigram search should match path substring")

    def test_fuzzy_spelling_fallback_on_typo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            store.index_text(
                "notes.md",
                "The mitm summarizer keeps prefix cache invariant across turns.",
            )
            hits = store.search("summrizer")
            self.assertTrue(hits, "Fuzzy fallback should recover minor spelling typo")
            self.assertIn("summarizer", hits[0].body)

    def test_existing_db_backfills_trigram_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            store1 = ContextStore(db)
            store1.index_text("old.log", "legacy_token_alpha_beta_gamma recorded before upgrade")
            con = sqlite3.connect(str(db))
            con.execute("DROP TRIGGER IF EXISTS chunks_tri_ai")
            con.execute("DROP TRIGGER IF EXISTS chunks_tri_ad")
            con.execute("DROP TRIGGER IF EXISTS chunks_tri_au")
            con.execute("DROP TABLE IF EXISTS chunks_fts_trigram")
            con.execute("DELETE FROM meta WHERE key = 'trigram_backfilled'")
            con.commit()
            con.close()

            store2 = ContextStore(db)
            hits = store2.search("alpha_beta")
            self.assertTrue(hits, "Backfill should index pre-existing chunks into chunks_fts_trigram")


class TestItem2And3MitmCompactorsDedupRereadDiff(unittest.TestCase):
    def _make_rewriter(self, tmp: str) -> PrefixRewriter:
        return PrefixRewriter(
            FrozenPrefixStore(Path(tmp) / "prefix.json"),
            tail_read_dedup=True,
            presend_condense_min_chars=4096,
        )

    def test_sqz_json_and_table_compaction_on_new_tail_respects_freeze_and_safe_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._make_rewriter(tmp)
            payload_json = json.dumps(
                {
                    "items": [
                        {
                            "id": i,
                            "name": f"sensor_{i}",
                            "null_a": None,
                            "null_b": None,
                            "empty_obj": {},
                            "empty_arr": [],
                            "request_id": f"req-{i}",
                            "correlation_id": f"corr-{i}",
                        }
                        for i in range(6)
                    ]
                },
                indent=2,
            )
            contents = [
                {
                    "role": "user",
                    "parts": [{"functionResponse": {"name": "api_query", "response": {"output": payload_json}}}],
                },
                {
                    "role": "user",
                    "parts": [{"functionResponse": {"name": "api_query_new", "response": {"output": payload_json}}}],
                },
            ]
            out, changed, _raw_c, _out_c = rw._apply_tail_presend_and_dedup(contents, start=0, freeze_until=1)
            self.assertTrue(changed)
            self.assertEqual(out[0]["parts"][0]["functionResponse"]["response"]["output"], payload_json)
            compacted = out[1]["parts"][0]["functionResponse"]["response"]["output"]
            self.assertLess(len(compacted), len(payload_json))
            self.assertNotIn("request_id", compacted)
            self.assertIn("sensor_5", compacted)

            pem_text = "-----BEGIN PRIVATE KEY-----\n" + ("A" * 400) + "\n-----END PRIVATE KEY-----\n"
            safe_contents = [
                {"role": "user", "parts": [{"functionResponse": {"name": "check_cert", "response": {"output": pem_text}}}]}
            ]
            out_s, changed_s, _, _ = rw._apply_tail_presend_and_dedup(safe_contents, start=0, freeze_until=0)
            self.assertFalse(changed_s)
            self.assertEqual(out_s[0]["parts"][0]["functionResponse"]["response"]["output"], pem_text)

    def test_generic_non_file_output_dedup_across_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._make_rewriter(tmp)
            repeated = "STATUS: OK\n" + "\n".join(f"service_{i}: healthy uptime=99.{i}%" for i in range(25))
            contents = [
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": repeated}}}]},
                {"role": "model", "parts": [{"text": "checking again"}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": repeated}}}]},
            ]
            out, changed, _, _ = rw._apply_tail_presend_and_dedup(contents, start=0, freeze_until=2)
            self.assertTrue(changed)
            self.assertEqual(out[0]["parts"][0]["functionResponse"]["response"]["output"], repeated)
            deduped = out[2]["parts"][0]["functionResponse"]["response"]["output"]
            self.assertIn("[deduped: run_command output identical to msg #1", deduped)
            self.assertLess(len(deduped), 140)

    def test_reread_diff_after_small_localized_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rw = self._make_rewriter(tmp)
            base_lines = [f"line_{i:03d} = {i}  # stable implementation detail" for i in range(60)]
            old_text = "\n".join(base_lines)
            new_lines = list(base_lines)
            new_lines[30] = "line_030 = 999  # updated constant"
            new_text = "\n".join(new_lines)

            contents = [
                {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "read_file", "args": {"path": "src/app.py"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "read_file", "response": {"output": old_text}}}]},
                {"role": "model", "parts": [{"functionCall": {"id": "c2", "name": "edit_file", "args": {"path": "src/app.py"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "c2", "name": "edit_file", "response": {"output": "edited"}}}]},
                {"role": "model", "parts": [{"functionCall": {"id": "c3", "name": "read_file", "args": {"path": "src/app.py"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "c3", "name": "read_file", "response": {"output": new_text}}}]},
            ]
            out, changed, _, _ = rw._apply_tail_presend_and_dedup(contents, start=0, freeze_until=4)
            self.assertTrue(changed)
            reread_out = out[5]["parts"][0]["functionResponse"]["response"]["output"]
            self.assertIn("[reread-diff:", reread_out)
            self.assertIn("-line_030 = 30", reread_out)
            self.assertIn("+line_030 = 999", reread_out)
            self.assertLess(len(reread_out), len(new_text) // 2)


class TestItem4MultiLangCallerRiskAndDirtyTestNudge(unittest.TestCase):
    def test_ts_and_cpp_breaking_signature_changes_warn_untouched_callers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ts_lib = root / "math.ts"
            ts_caller = root / "app.ts"
            old_ts = "export function computeGain(x: number, y?: number): number { return x; }\n"
            new_ts = "export function computeGain(x: number, y: number, mode: string): number { return x; }\n"
            ts_lib.write_text(new_ts, encoding="utf-8")
            ts_caller.write_text("import { computeGain } from './math';\nconst g = computeGain(10);\n", encoding="utf-8")

            ts_warns = detect_breaking_signature_changes(
                {ts_lib: new_ts},
                {ts_lib: old_ts.encode("utf-8")},
                set(),
                root=root,
            )
            self.assertTrue(ts_warns)
            self.assertIn("[caller-risk]", ts_warns[0])
            self.assertIn("computeGain", ts_warns[0])
            self.assertIn("app.ts", ts_warns[0])

            cpp_hdr = root / "dsp.hpp"
            cpp_caller = root / "main.cpp"
            old_cpp = "double filterSample(double x, int order = 2);\n"
            new_cpp = "double filterSample(double x, int order, double gain);\n"
            cpp_hdr.write_text(new_cpp, encoding="utf-8")
            cpp_caller.write_text('#include "dsp.hpp"\nint main() { return (int)filterSample(1.0); }\n', encoding="utf-8")

            cpp_warns = detect_breaking_signature_changes(
                {cpp_hdr: new_cpp},
                {cpp_hdr: old_cpp.encode("utf-8")},
                set(),
                root=root,
            )
            self.assertTrue(cpp_warns)
            self.assertIn("[caller-risk]", cpp_warns[0])
            self.assertIn("filterSample", cpp_warns[0])
            self.assertIn("main.cpp", cpp_warns[0])

    def test_risky_edit_test_nudge_and_dirty_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "auth.py"
            old_src = "def check(token):\n    return bool(token)\n"
            new_src = "def check(token):\n    if not token:\n        raise ValueError('bad auth')\n    return True\n"
            warns = detect_risky_edit_needs_test(
                {p: new_src},
                {p: old_src.encode("utf-8")},
                set(),
                verify_ran=False,
            )
            self.assertTrue(warns and "[test-nudge]" in warns[0])
            self.assertEqual(
                detect_risky_edit_needs_test({p: new_src}, {p: old_src.encode("utf-8")}, set(), verify_ran=True),
                [],
            )

            cfg = Config(data_dir=Path(tmp) / "fb_data")
            sid = "conv-dirty-roundtrip"
            post_res = handle_post_tool_use(
                {
                    "conversationId": sid,
                    "tool_name": "edit_file",
                    "tool_input": {"path": "src/auth.py"},
                    "tool_response": {"output": "ok"},
                },
                config=cfg,
            )
            self.assertIn("[test-nudge]", post_res.get("hookSpecificOutput", {}).get("additionalContext", ""))
            self.assertEqual(get_dirty_untested_files(cfg, sid), ["src/auth.py"])

            process_hook_payload(
                {
                    "conversationId": sid,
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "python -m pytest tests/ -q"}},
                },
                config=cfg,
            )
            self.assertEqual(get_dirty_untested_files(cfg, sid), [])


class TestItem5WebFetchGuard(unittest.TestCase):
    def test_blocks_external_curl_and_webfetch_but_allows_localhost_and_safe_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_urls=True)
            res_ext = process_hook_payload(
                {
                    "conversationId": "conv-wf-1",
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "curl https://example.com/api/data"}},
                },
                config=cfg,
            )
            self.assertEqual(res_ext["decision"], "deny")
            self.assertIn("fb_fetch", res_ext["reason"])

            res_iwr = process_hook_payload(
                {
                    "conversationId": "conv-wf-2",
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "iwr https://docs.python.org/3/"}},
                },
                config=cfg,
            )
            self.assertEqual(res_iwr["decision"], "deny")

            res_wf = process_hook_payload(
                {
                    "conversationId": "conv-wf-3",
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "WebFetch", "args": {"url": "https://example.com/guide"}},
                },
                config=cfg,
            )
            self.assertEqual(res_wf["decision"], "deny")

            for tc in (
                {"name": "run_command", "args": {"CommandLine": "curl http://127.0.0.1:8080/health"}},
                {"name": "run_command", "args": {"CommandLine": "curl -s https://example.com/a.json | jq .version"}},
                {"name": "run_command", "args": {"CommandLine": "curl -o out.tgz https://example.com/a.tgz"}},
                {"name": "WebFetch", "args": {"url": "http://localhost:3000/status"}},
            ):
                res_ok = process_hook_payload(
                    {"conversationId": "conv-wf-ok", "hookEventName": "PreToolUse", "toolCall": tc},
                    config=cfg,
                )
                self.assertEqual(res_ok["decision"], "allow", f"Expected allow for {tc}")


class TestItem6PerCommandFormatters(unittest.TestCase):
    def test_git_log_and_status_formatters(self) -> None:
        log_blocks = "\n".join(
            f"commit {i:040x}\nAuthor: Alice Dev <alice@example.com>\nDate:   Mon Dec 28 10:00:{i:02d} 2026 +0700\n\n    feat: change #{i}\n"
            for i in range(25)
        )
        res = condense(log_blocks, max_bytes=1200)
        self.assertTrue(res.strategy.startswith("git_log"), f"got {res.strategy}")
        self.assertLess(res.out_bytes, res.raw_bytes)
        self.assertIn("feat: change #0", res.text)

        status_text = (
            "On branch main\n"
            "Changes to be committed:\n"
            '  (use "git restore --staged <file>..." to unstage)\n'
            + "\n".join(f"\tmodified:   src/mod_{i}.py" for i in range(40))
            + "\n\nChanges not staged for commit:\n"
            '  (use "git add <file>..." to update what will be committed)\n'
            '  (use "git restore <file>..." to discard changes in working directory)\n'
            "\tmodified:   src/dirty.py\n"
        )
        res_st = condense(status_text, max_bytes=900)
        self.assertTrue(res_st.strategy.startswith("git_status"), f"got {res_st.strategy}")
        self.assertNotIn('use "git restore', res_st.text)
        self.assertIn("src/dirty.py", res_st.text)

    def test_ruff_mypy_and_tsc_eslint_formatters(self) -> None:
        ruff_out = "\n".join(
            f"src/a.py:{i}:5: F401 `os` imported but unused\n"
            f"  |\n{i} | import os\n  |        ^^ F401\n  = help: Remove unused import: `os`\n"
            for i in range(1, 30)
        ) + "\nFound 29 errors.\n"
        res_r = condense(ruff_out, max_bytes=1400)
        self.assertTrue(res_r.strategy.startswith("ruff_mypy"), f"got {res_r.strategy}")
        self.assertIn("Found 29 errors.", res_r.text)
        self.assertIn("src/a.py:1:5: F401", res_r.text)
        self.assertNotIn("= help:", res_r.text)

        tsc_out = "\n".join(
            f"src/ui.ts({i},12): error TS2322: Type 'string' is not assignable to type 'number'.\n"
            "  The expected type comes from property 'count' which is declared here.\n\n"
            for i in range(1, 25)
        ) + "Found 24 errors in 1 file.\n"
        res_t = condense(tsc_out, max_bytes=1600)
        self.assertTrue(res_t.strategy.startswith("tsc"), f"got {res_t.strategy}")
        self.assertIn("TS2322", res_t.text)
        self.assertIn("Found 24 errors", res_t.text)

        eslint_out = (
            "\n/repo/src/index.ts\n"
            + "\n".join(f"  {i}:4  error  Unexpected var  no-var\n" for i in range(1, 35))
            + "\n✖ 34 problems (34 errors, 0 warnings)\n"
        )
        res_e = condense(eslint_out, max_bytes=1200)
        self.assertTrue(res_e.strategy.startswith("eslint"), f"got {res_e.strategy}")
        self.assertIn("no-var", res_e.text)
        self.assertIn("34 problems", res_e.text)


if __name__ == "__main__":
    unittest.main()
