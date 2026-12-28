"""Tests for the 6 Headroom DNA context transforms (v1.5.0)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from frostbyte.composite_tools import read_slices
from frostbyte.condenser import condense
from frostbyte.headroom_transforms import (
    build_relevance_query,
    densify_json_arrays,
    detect_volatile_prefix,
    elide_dense_lines,
    expand_csv_schema,
    fold_repeated_blocks,
    is_cold_prefix,
    relevance_split_text,
    unfold_repeated_blocks,
)
from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter


class TestHeadroomDNA1JsonCsvSchema(unittest.TestCase):
    def test_lossless_csv_schema_round_trip_and_savings(self) -> None:
        rows = [
            {
                "id": i,
                "service": f"seismic_node_{i}",
                "status": "ok" if i % 4 else "warn",
                "latency_ms": round(12.5 + i * 0.3, 2),
                "healthy": i % 4 != 0,
                "note": None if i % 3 == 0 else f"zone,a-{i}",
            }
            for i in range(18)
        ]
        raw = json.dumps(rows, indent=2)
        out, changed, mode = densify_json_arrays(raw, allow_lossy=False)
        self.assertTrue(changed)
        self.assertEqual(mode, "csv_schema_lossless")
        self.assertLess(len(out), int(len(raw) * 0.55))
        # Exact lossless inverse verification
        decoded = expand_csv_schema(out)
        self.assertEqual(decoded, rows)

    def test_anomaly_and_query_preservation_for_large_arrays(self) -> None:
        rows = [
            {"id": i, "svc": f"worker_{i}", "status": "ok", "latency": 15}
            for i in range(80)
        ]
        rows[37] = {"id": 37, "svc": "auth_gateway", "status": "error", "latency": 4900}
        rows[52] = {"id": 52, "svc": "seismic_dsp", "status": "ok", "latency": 16}
        raw = json.dumps({"total": 80, "items": rows}, indent=2)

        q_toks = build_relevance_query("check seismic_dsp latency")
        out, changed, mode = densify_json_arrays(
            raw,
            max_lossless_rows=40,
            max_kept_rows=20,
            allow_lossy=True,
            query_tokens=q_toks,
        )
        self.assertTrue(changed)
        self.assertEqual(mode, "csv_schema_anomaly")
        self.assertIn('"total":80', out)
        self.assertIn("37,auth_gateway,error,4900", out)
        self.assertIn("52,seismic_dsp,ok,16", out)
        self.assertIn("items omitted", out)
        self.assertLess(len(out), len(raw) // 3)

        # End-to-end condense() on large wrapped JSON must preserve anomaly + query via csv-schema
        res = condense(raw, max_bytes=3000, relevance_query="seismic_dsp")
        self.assertTrue(res.condensed)
        self.assertIn("json", res.strategy)
        self.assertIn("csv_schema", res.strategy)
        self.assertIn("auth_gateway", res.text)
        self.assertIn("4900", res.text)
        self.assertIn("seismic_dsp", res.text)


class TestHeadroomDNA2RelevanceSplit(unittest.TestCase):
    def test_relevance_split_keeps_middle_query_match_and_condense_integration(self) -> None:
        sections = [
            f"### Section {i}\n" + "\n".join(f"routine metric alpha_{i}_{j} = {j}" for j in range(6))
            for i in range(25)
        ]
        sections[12] = (
            "### Section 12\n"
            "Function parse_seismic_header encountered checksum mismatch in channel BHZ\n"
            "expected_crc=0x9f12 actual_crc=0x0041\n"
            "retransmit triggered for station JKT01"
        )
        raw = "\n\n".join(sections)
        q_toks = build_relevance_query("why did parse_seismic_header fail on station JKT01")
        out, changed = relevance_split_text(raw, q_toks, max_chars=1400)
        self.assertTrue(changed)
        self.assertIn("parse_seismic_header", out)
        self.assertIn("JKT01", out)
        self.assertLessEqual(len(out), 1400)

        res = condense(raw, max_bytes=1600, relevance_query="parse_seismic_header JKT01")
        self.assertTrue(res.condensed)
        self.assertIn("relevance_split", res.strategy)
        self.assertIn("parse_seismic_header", res.text)
        self.assertIn("JKT01", res.text)


class TestHeadroomDNA3ColdPrefixAndReadMaturation(unittest.TestCase):
    def _build_conversation(self) -> list[dict]:
        old_file_body = "\n".join(
            [f"def helper_fn_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(45)]
        )
        active_file_body = "\n".join(
            [f"def active_fn_{i}(v: str) -> str:\n    return v.strip() + '{i}'\n" for i in range(45)]
        )
        return [
            {"role": "user", "parts": [{"text": "Inspect old_module.py"}]},
            {"role": "model", "parts": [{"functionCall": {"id": "r1", "name": "read_file", "args": {"path": "src/old_module.py"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "r1", "name": "read_file", "response": {"output": old_file_body}}}]},
            {"role": "model", "parts": [{"functionCall": {"id": "w1", "name": "edit_file", "args": {"path": "src/old_module.py"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "w1", "name": "edit_file", "response": {"output": "edited ok"}}}]},
            {"role": "model", "parts": [{"text": "Done editing old_module.py"}]},
            {"role": "user", "parts": [{"text": "Now inspect active_module.py"}]},
            {"role": "model", "parts": [{"functionCall": {"id": "r2", "name": "read_file", "args": {"path": "src/active_module.py"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "r2", "name": "read_file", "response": {"output": active_file_body}}}]},
            {"role": "model", "parts": [{"text": "Reading active_module.py now."}]},
        ]

    def test_warm_prefix_never_mutates_and_cold_prefix_matures_old_reads_only(self) -> None:
        self.assertFalse(is_cold_prefix(idle_seconds=45.0, prior_cached_tokens=50000, prior_input_tokens=60000))
        self.assertTrue(is_cold_prefix(idle_seconds=400.0))
        self.assertFalse(is_cold_prefix(idle_seconds=75.0, prior_cached_tokens=0, prior_input_tokens=15000))

        conv = self._build_conversation()
        active_orig = conv[8]["parts"][0]["functionResponse"]["response"]["output"]

        with tempfile.TemporaryDirectory() as tmp:
            rw = PrefixRewriter(FrozenPrefixStore(Path(tmp) / "prefix.json"), min_messages=4)
            # Warm turn -> cold_recompacted must be False
            warm_res = rw.apply(conv, idle_seconds=15.0, prior_cached_tokens=40000, prior_input_tokens=45000)
            self.assertFalse(warm_res["cold_recompacted"])

            # Cold turn -> old edited/quiet read matured, active tail read stays 100% verbatim
            cold_res = rw.apply(conv, idle_seconds=420.0)
            self.assertTrue(cold_res["cold_recompacted"])
            self.assertEqual(cold_res["cold_recompact_stats"]["matured_reads"], 1)
            matured_out = cold_res["contents"][2]["parts"][0]["functionResponse"]["response"]["output"]
            self.assertIn("[matured-read: src/old_module.py", matured_out)
            self.assertIn("[omitted symbols:", matured_out)
            self.assertIn("helper_fn_0", matured_out)
            # Active tail read must remain untouched
            self.assertEqual(
                cold_res["contents"][8]["parts"][0]["functionResponse"]["response"]["output"],
                active_orig,
            )


class TestHeadroomDNA4RepeatedBlockFold(unittest.TestCase):
    def test_fold_and_exact_unfold_round_trip(self) -> None:
        block = (
            "WARN [worker-pool] connection reset by peer on upstream socket\n"
            "  at Transport.readFrame (transport.py:142)\n"
            "  at SessionLoop.poll (session.py:88)\n"
            "  retrying with exponential backoff in 250ms..."
        )
        raw = "\n".join([f"event #{i}\n{block}" for i in range(6)]) + "\n"
        folded, changed = fold_repeated_blocks(raw)
        self.assertTrue(changed)
        self.assertIn("[repeated block #", folded)
        self.assertLess(len(folded), int(len(raw) * 0.55))
        self.assertEqual(unfold_repeated_blocks(folded), raw)

    def test_fold_skips_valid_json_and_python_source(self) -> None:
        py_src = "\n".join([f"def f{i}():\n    x = 1\n    y = 2\n    return x + y" for i in range(6)])
        out_py, ch_py = fold_repeated_blocks(py_src)
        self.assertFalse(ch_py)
        self.assertEqual(out_py, py_src)


class TestHeadroomDNA5DenseLineElider(unittest.TestCase):
    def test_elides_minified_js_and_base64_but_protects_normal_and_tags(self) -> None:
        minified = "var _0x1a=function(a,b){" + ("a=b+1;" * 220) + "return a;};"
        minified_spaced = "var a=1,b=2;" + "".join(f"function _f{i}(x){{return x*{i}+a-b;}}" for i in range(60))
        prose_long = " ".join(["This normal documentation paragraph explains system telemetry and caching."] * 22)
        b64_line = "payload=data:image/png;base64," + ("A" * 600)
        tag_line = "<SYSTEM_MESSAGE>" + ("x" * 900) + "</SYSTEM_MESSAGE>"
        raw = "\n".join(["normal status ok", minified, minified_spaced, prose_long, b64_line, tag_line, "done"])
        out, count = elide_dense_lines(raw)
        self.assertEqual(count, 3)
        self.assertIn("[dense line elided:", out)
        self.assertIn("[base64 elided: 600 chars]", out)
        self.assertIn("normal status ok", out)
        self.assertIn(prose_long, out)
        self.assertIn(tag_line, out)


class TestHeadroomDNA6OmittedSymbolsAndVolatileDetector(unittest.TestCase):
    def test_fb_read_slices_partial_lists_omitted_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code = "\n".join(
                [
                    f"def compute_stage_{i}(val: int) -> int:\n"
                    + f'    """Stage {i} detailed documentation {"x" * 80}."""\n'
                    + f"    return val * {i + 1}\n"
                    for i in range(30)
                ]
            )
            fp = root / "pipeline.py"
            fp.write_text(code, encoding="utf-8")
            out = read_slices([{"path": "pipeline.py", "start_line": 1, "end_line": 120}], root=root, max_bytes=900)
            self.assertIn("[PARTIAL:", out)
            self.assertIn("[omitted symbols:", out)
            self.assertIn("compute_stage_", out)

    def test_detect_volatile_prefix_is_passive_and_ignores_additional_metadata(self) -> None:
        contents = [
            {"role": "user", "parts": [{"text": "Hello\n<ADDITIONAL_METADATA>The current local time is: 2026-12-28T22:16:50+07:00</ADDITIONAL_METADATA>"}]},
            {"role": "model", "parts": [{"text": "trace_id=abc1234567890 at 2026-12-28T22:16:51Z"}]},
            {"role": "user", "parts": [{"text": "Latest live message"}]},
        ]
        sys_instr = "System prompt generated at 2026-12-28T22:16:50Z uuid=550e8400-e29b-41d4-a716-446655440000"
        findings = detect_volatile_prefix(contents, system_instruction=sys_instr, freeze_until=2)
        kinds = {f.kind for f in findings}
        self.assertIn("iso_timestamp", kinds)
        self.assertIn("uuid_v4", kinds)
        self.assertIn("ephemeral_id", kinds)
        # Ensure zero findings came from ADDITIONAL_METADATA in msg 0
        self.assertFalse(any(f.msg_index == 0 for f in findings))


if __name__ == "__main__":
    unittest.main()


def test_adversarial_round_trip_and_preservation():
    rows = [
        {"i": i, "value": ("__NULL__", None, "__MISSING__", "a,b\r\nc", "\\tail")[i % 5],
         "nested": {"x": [True, None, i]}, "num": 9007199254740993 if i % 2 else 2.5}
        for i in range(80)
    ]
    rows[3]["extra"] = None
    out, changed, _ = densify_json_arrays(json.dumps(rows))
    assert changed
    assert json.dumps(expand_csv_schema(out), sort_keys=True) == json.dumps(rows, sort_keys=True)
    logs = "INFO first line with context\nINFO second line with context\nINFO third line with context\n" * 30
    for unchanged in (logs.replace("\n", "\r\n"), logs + "[repeated block #1 (3 lines, same as lines 1-3)]\n",
                      "result = calculate(value)\ncache[result] = value\nprint(result)\n" * 30):
        assert fold_repeated_blocks(unchanged) == (unchanged, False)
    frame = "    at function (" + "dir/" * 590 + "file.js:1:2)"
    assert elide_dense_lines(frame) == (frame, 0)
    assert not is_cold_prefix(idle_seconds=330, prior_cached_tokens=1)


def test_crowded_anomalies_keep_query_error_first():
    rows = [{"name": "normal", "status": "ok", "info": "x" * 100} for _ in range(200)]
    for i in range(20, 80):
        rows[i] = {"name": "target" if i == 75 else "error", "status": "failure", "info": f"special{i}"}
    out, changed, _ = densify_json_arrays(json.dumps(rows), max_lossless_rows=20, max_kept_rows=15,
                                           allow_lossy=True, query_tokens={"target"})
    assert changed and "special75" in out and "anomaly and" in out


def test_fold_repeated_blocks_handles_real_traceback_logs_without_folding_code():
    pytest_log = (
        "2026-01-01 00:00:01 ERROR test_foo failed\n"
        '  File "a.py", line 10, in test_foo\n'
        "    assert x == 1\n"
        "AssertionError: expected 1 got 2\n"
    ) * 6
    folded, changed = fold_repeated_blocks(pytest_log, min_save_bytes=1)
    assert changed
    assert unfold_repeated_blocks(folded) == pytest_log


def test_p1_03_sqz_dense_elision_requires_archive_source_id_or_passes_lossless(tmp_path):
    """P1-03: Dense line elision in _sqz_compact_response_part must NEVER drop tail facts without recovery source_id."""
    from frostbyte.context_store import ContextStore
    from frostbyte.mitm_summarizer import _sqz_compact_response_part

    dense_js = ("function a(b,c){return b+c;}" * 80) + "const VERDICT='DENY_SYNTHETIC';"
    assert len(dense_js) > 1500
    part = {"functionResponse": {"name": "read_file", "response": {"output": dense_js}}}

    # 1. Without context_store -> fail-safe lossless (returns None; DENY_SYNTHETIC untouched)
    assert _sqz_compact_response_part(part, context_store=None) is None

    # 2. With broken context_store -> fail-safe lossless (returns None)
    class _BrokenStore:
        def index_text(self, *args, **kwargs):
            raise RuntimeError("db unavailable")

    assert _sqz_compact_response_part(part, context_store=_BrokenStore()) is None

    # 3. With valid ContextStore -> elides dense line AND attaches recoverable source_id
    store = ContextStore(tmp_path / "ctx.db")
    compacted = _sqz_compact_response_part(part, context_store=store, tool_name="read_file")
    assert compacted is not None
    resp = compacted["functionResponse"]["response"]
    sid = resp.get("source_id")
    assert isinstance(sid, int) and sid > 0
    assert f"source_id={sid}" in resp["output"]
    hits = store.search("DENY_SYNTHETIC", source_id=sid)
    assert hits and any("DENY_SYNTHETIC" in h.snippet for h in hits)


def test_generic_condenser_preserves_dense_output_within_budget():
    from frostbyte.condenser import condense

    raw = "const rules={" + "".join(f"f{i}:()=>{{return {i};}}," for i in range(90))
    raw += '};const FINAL_DECISION="DENY_SYNTHETIC";'
    assert condense(raw, max_bytes=4096).text == raw

