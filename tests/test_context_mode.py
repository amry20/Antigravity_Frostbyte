"""Tests for Context Mode port (ContextStore FTS5, sandbox, MCP server, MITM externalization)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte.cli import main as cli_main
from frostbyte.config import Config
from frostbyte.context_store import ContextStore, externalize_large_function_responses
from frostbyte.mcp_server import handle_mcp_request
from frostbyte.sandbox import execute_batch, execute_code


class ContextStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "context.db"
        self.store = ContextStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_index_and_search_markdown_and_stats(self) -> None:
        md = (
            "# Overview\n"
            "FrostByte condenses noisy CLI output.\n\n"
            "## Authentication\n"
            "OAuth2 tokens expire after 3600 seconds and refresh automatically.\n\n"
            "## Database\n"
            "SQLite FTS5 uses BM25 ranking with porter stemming.\n"
        ) * 5
        res = self.store.index_text("docs:architecture", md, source_type="markdown")
        self.assertGreater(res.source_id, 0)
        self.assertGreater(res.chunks, 0)
        self.assertEqual(res.label, "docs:architecture")

        hits = self.store.search(["BM25 porter stemming"], limit=3, source_id=res.source_id)
        self.assertTrue(hits)
        self.assertIn("BM25", hits[0].body)

        # Fallback AND -> OR -> prefix/LIKE
        hits_or = self.store.search(["SQLite nonexistentterm"], limit=2)
        self.assertTrue(hits_or)

        st = self.store.stats()
        self.assertEqual(st["sources"], 1)
        self.assertGreaterEqual(st["searches"], 2)
        self.assertGreater(st["bytes_avoided"], 0)
        self.assertGreater(st["est_tokens_avoided"], 0)

        removed = self.store.purge()
        self.assertEqual(removed, 1)
        self.assertEqual(self.store.stats()["sources"], 0)

    def test_externalize_large_function_responses_idempotent(self) -> None:
        big_text = ("Line with seismic waveform telemetry sample=42.\n" * 600)
        contents = [
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": "run_command",
                            "response": {"output": big_text},
                        }
                    },
                    {
                        "functionResponse": {
                            "name": "fb_search",
                            "response": {"output": big_text},
                        }
                    },
                ],
            }
        ]
        res1 = externalize_large_function_responses(contents, self.store, min_bytes=4096)
        self.assertEqual(res1["externalized"], 1)
        self.assertGreater(res1["saved_chars"], 10_000)

        stub = contents[0]["parts"][0]["functionResponse"]["response"]["output"]
        self.assertIn("[frostbyte: archived in ContextStore source #", stub)
        # fb_search must not be externalized
        self.assertEqual(contents[0]["parts"][1]["functionResponse"]["response"]["output"], big_text)

        # Second pass is idempotent
        res2 = externalize_large_function_responses(contents, self.store, min_bytes=4096)
        self.assertEqual(res2["externalized"], 0)

    def test_externalize_nested_mcp_function_response_recursive(self) -> None:
        big_text = "MCP nested symbol match: nsi_adc_init()\n" * 500
        contents = [
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": "call_mcp_tool",
                            "response": {
                                "result": {
                                    "content": [
                                        {"type": "text", "text": big_text},
                                    ]
                                }
                            },
                        }
                    },
                    {
                        "functionResponse": {
                            "name": "call_mcp_tool",
                            "response": {
                                "result": {
                                    "stdout": big_text,
                                }
                            },
                        }
                    },
                ],
            }
        ]
        res1 = externalize_large_function_responses(contents, self.store, min_bytes=4096)
        self.assertEqual(res1["externalized"], 2)
        self.assertGreater(res1["saved_chars"], 20_000)
        stub0 = contents[0]["parts"][0]["functionResponse"]["response"]["result"]["content"][0]["text"]
        stub1 = contents[0]["parts"][1]["functionResponse"]["response"]["result"]["stdout"]
        self.assertIn("[frostbyte: archived in ContextStore source #", stub0)
        self.assertIn("[frostbyte: archived in ContextStore source #", stub1)
        res2 = externalize_large_function_responses(contents, self.store, min_bytes=4096)
        self.assertEqual(res2["externalized"], 0)

    def test_externalize_preserve_latest_keeps_fresh_response_until_next_turn(self) -> None:
        big_text = "Latest telemetry line\n" * 400
        older_msg = {
            "role": "user",
            "parts": [{"functionResponse": {"name": "run_command", "response": {"output": big_text}}}],
        }
        model_msg = {"role": "model", "parts": [{"text": "Checking latest output."}]}
        latest_msg = {
            "role": "user",
            "parts": [{"functionResponse": {"name": "read_file", "response": {"output": big_text}}}],
        }
        contents = [older_msg, model_msg, latest_msg]
        res = externalize_large_function_responses(
            contents,
            self.store,
            min_bytes=4096,
            preserve_latest=True,
        )
        self.assertEqual(res["externalized"], 1)
        self.assertIn("[frostbyte: archived in ContextStore source #", older_msg["parts"][0]["functionResponse"]["response"]["output"])
        self.assertEqual(latest_msg["parts"][0]["functionResponse"]["response"]["output"], big_text)

    def test_preserve_latest_batch_cap_archives_extra_siblings(self) -> None:
        big_ok_1 = ("normal payload alpha beta gamma delta\n" * 400)  # ~15.2 KB
        big_err = ("Traceback (most recent call last):\nAssertionError: boom\n" + ("ctx line\n" * 1600))  # ~14.4 KB
        big_ok_2 = ("another big dump epsilon zeta eta theta\n" * 450)  # ~18.0 KB
        latest_msg = {
            "role": "user",
            "parts": [
                {"functionResponse": {"name": "read_file", "response": {"output": big_ok_1}}},
                {"functionResponse": {"name": "run_command", "response": {"output": big_err}}},
                {"functionResponse": {"name": "read_file", "response": {"output": big_ok_2}}},
            ],
        }
        contents = [latest_msg]
        res = externalize_large_function_responses(
            contents,
            self.store,
            min_bytes=4096,
            preserve_latest=True,
            preserve_latest_max_bytes=24576,
        )
        # Error sibling stays raw; the 2 non-error oversized siblings are archived before first send.
        self.assertEqual(res["externalized"], 2)
        self.assertEqual(res["raw_preserved_indices"], [])
        self.assertEqual(res["raw_preserved_parts"], [(0, 1)])
        self.assertIn("[frostbyte: archived in ContextStore source #", latest_msg["parts"][0]["functionResponse"]["response"]["output"])
        self.assertEqual(latest_msg["parts"][1]["functionResponse"]["response"]["output"], big_err)
        self.assertIn("[frostbyte: archived in ContextStore source #", latest_msg["parts"][2]["functionResponse"]["response"]["output"])

        # Turn 2 replay: raw IDE history with skip_part_indices={0: {1}} must stay byte-identical
        # (siblings stay archived; no un-externalization leak or prefix cache bust).
        turn2_msg0 = {
            "role": "user",
            "parts": [
                {"functionResponse": {"name": "read_file", "response": {"output": big_ok_1}}},
                {"functionResponse": {"name": "run_command", "response": {"output": big_err}}},
                {"functionResponse": {"name": "read_file", "response": {"output": big_ok_2}}},
            ],
        }
        turn2_contents = [turn2_msg0, {"role": "model", "parts": [{"text": "Investigating."}]}]
        res2 = externalize_large_function_responses(
            turn2_contents,
            self.store,
            min_bytes=4096,
            preserve_latest=True,
            preserve_latest_max_bytes=24576,
            skip_part_indices={0: {1}},
        )
        self.assertEqual(res2["externalized"], 2)
        self.assertEqual(turn2_msg0, latest_msg)

    def test_preserve_latest_batch_cap_archives_sub_threshold_parallel_siblings(self) -> None:
        # 4 parallel parts of ~10 KB each (40 KB total > 24 KB cap), each below min_bytes=20480.
        parts_raw = [
            ("subthreshold payload " + f"file_{i} " + ("x" * 60) + "\n") * 120
            for i in range(4)
        ]
        turn1_msg = {
            "role": "user",
            "parts": [
                {"functionResponse": {"name": "read_file", "response": {"output": txt}}}
                for txt in parts_raw
            ],
        }
        res1 = externalize_large_function_responses(
            [turn1_msg],
            self.store,
            min_bytes=20480,
            preserve_latest=True,
            preserve_latest_max_bytes=24576,
        )
        self.assertEqual(res1["externalized"], 3)
        self.assertEqual(res1["raw_preserved_indices"], [])
        self.assertEqual(len(res1["raw_preserved_parts"]), 1)
        kept_idx = res1["raw_preserved_parts"][0][1]
        self.assertEqual(turn1_msg["parts"][kept_idx]["functionResponse"]["response"]["output"], parts_raw[kept_idx])

        # Turn 2 replay stays byte-identical using skip_part_indices.
        turn2_msg = {
            "role": "user",
            "parts": [
                {"functionResponse": {"name": "read_file", "response": {"output": txt}}}
                for txt in parts_raw
            ],
        }
        res2 = externalize_large_function_responses(
            [turn2_msg, {"role": "model", "parts": [{"text": "ok"}]}],
            self.store,
            min_bytes=20480,
            preserve_latest=True,
            preserve_latest_max_bytes=24576,
            skip_part_indices={0: {kept_idx}},
        )
        self.assertEqual(res2["externalized"], 3)
        self.assertEqual(turn2_msg, turn1_msg)

    def test_preserve_latest_single_max_bytes_archives_massive_single_response(self) -> None:
        huge = "\n".join(f"row_{i:05d}: " + ("M" * 90) for i in range(900)) + "\n"  # ~90 KB > 64 KB cap
        turn1_msg = {
            "role": "user",
            "parts": [{"functionResponse": {"name": "run_command", "response": {"output": huge}}}],
        }
        res1 = externalize_large_function_responses(
            [turn1_msg],
            self.store,
            min_bytes=32768,
            preserve_latest=True,
            preserve_latest_single_max_bytes=65536,
        )
        self.assertEqual(res1["externalized"], 1)
        self.assertEqual(res1["raw_preserved_indices"], [])
        self.assertEqual(res1["raw_preserved_parts"], [])
        self.assertIn("[frostbyte: archived in ContextStore source #", turn1_msg["parts"][0]["functionResponse"]["response"]["output"])

        # Turn 2 replay without pinning must reproduce the exact same stub (byte-stable KV cache).
        turn2_msg = {
            "role": "user",
            "parts": [{"functionResponse": {"name": "run_command", "response": {"output": huge}}}],
        }
        res2 = externalize_large_function_responses(
            [turn2_msg, {"role": "model", "parts": [{"text": "ok"}]}],
            self.store,
            min_bytes=32768,
            preserve_latest=True,
            preserve_latest_single_max_bytes=65536,
        )
        self.assertEqual(res2["externalized"], 1)
        self.assertEqual(turn2_msg, turn1_msg)

    def test_externalize_snaps_head_and_tail_to_line_boundaries(self) -> None:
        raw_lines = [f"LINE_{i:03d}: payload token alpha beta gamma delta" for i in range(1, 220)]
        big_text = "\n".join(raw_lines) + "\n"
        contents = [
            {
                "role": "user",
                "parts": [{"functionResponse": {"name": "read_file", "response": {"output": big_text}}}],
            }
        ]
        res = externalize_large_function_responses(contents, self.store, min_bytes=4096)
        self.assertEqual(res["externalized"], 1)
        stub = contents[0]["parts"][0]["functionResponse"]["response"]["output"]
        head_part, rest = stub.split("\n\n[frostbyte: archived in ContextStore source #", 1)
        _, tail_part = rest.split("]\n\n", 1)
        # Head must end on a complete line; tail must begin on a complete line
        self.assertTrue(head_part.splitlines()[-1].endswith("delta"))
        self.assertTrue(tail_part.splitlines()[0].startswith("LINE_"))

    def test_archive_hints_locate_omitted_root_cause(self) -> None:
        from subprocess import CompletedProcess

        from frostbyte.dev_tools import diagnose_command
        from frostbyte.runner import run_wrapped_command

        evidence = "ROOT_CAUSE RETRY_ZERO_REJECTED"
        lines = [f"INFO pipeline sample {i:04d} completed successfully" for i in range(360)]
        lines[159:161] = ["", evidence]
        raw = "\r\n".join(lines)
        cfg = Config(data_dir=self.db_path.parent, max_bytes=2048)
        for pathway in ("diagnose", "runner", "externalize"):
            with self.subTest(pathway=pathway):
                if pathway == "diagnose":
                    completed = CompletedProcess("diagnose_fixture", returncode=1, stdout=raw, stderr="")
                    with patch("frostbyte.dev_tools.subprocess.run", return_value=completed):
                        preview = diagnose_command("diagnose_fixture", store=self.store, max_bytes=2048)
                elif pathway == "runner":
                    with patch("frostbyte.runner.execute_raw_command", return_value=(1, raw)):
                        code, preview = run_wrapped_command("python diagnose_fixture.py", config=cfg)
                    self.assertEqual(code, 1)
                else:
                    payload = {"output": raw}
                    contents = [{"parts": [{"functionResponse": {"name": "diagnose", "response": payload}}]}]
                    result = externalize_large_function_responses(contents, self.store, min_bytes=4096)
                    self.assertEqual(result["externalized"], 1)
                    preview = payload["output"]

                self.assertNotIn(evidence, preview)
                self.assertIn("Read lines 158-164 via fb_read_slices", preview)
                source_id = self.store.list_sources()[0]["id"]
                self.assertRegex(preview, rf"source(?:_id=| #){source_id}\b")
                recovered = self.store.read_lines(source_id, start_line=158, end_line=164)
                self.assertIsNotNone(recovered)
                self.assertIn(f"161: {evidence}", recovered["lines"])
                self.assertIn(f'ctx-search --source {source_id} --limit 1 "root cause"', preview)
                hits = self.store.search("root cause", source_id=source_id, limit=1)
                self.assertTrue(any(evidence in hit.body for hit in hits))

    def test_context_store_read_lines(self) -> None:
        raw = "\n".join(f"row_{i}" for i in range(1, 15))
        res = self.store.index_text("cmd:rows", raw)
        sliced = self.store.read_lines(res.source_id, start_line=5, end_line=8)
        self.assertIsNotNone(sliced)
        assert sliced is not None
        self.assertEqual(sliced["total_lines"], 14)
        self.assertEqual(sliced["lines"], ["5: row_5", "6: row_6", "7: row_7", "8: row_8"])
        self.assertIsNone(self.store.read_lines(999999, start_line=1, end_line=10))


class SandboxTests(unittest.TestCase):
    def test_execute_code_python_and_env_sanitized(self) -> None:
        with patch.dict("os.environ", {"OPENAI_API_KEY": "secret-should-not-leak"}):
            r = execute_code(
                "python",
                "import os; print('KEY=' + str(os.environ.get('OPENAI_API_KEY', 'MISSING')))",
                timeout_ms=10_000,
            )
        self.assertEqual(r.exit_code, 0)
        self.assertIn("KEY=MISSING", r.output)

    def test_execute_batch_and_auto_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            res = execute_batch(
                commands=[
                    "echo hello-batch",
                    "exit 2",
                ],
                queries=["hello-batch"],
                store=store,
                timeout_ms=10_000,
            )
            self.assertEqual(len(res["commands"]), 2)
            self.assertEqual(res["commands"][0]["exit_code"], 0)
            self.assertEqual(res["commands"][1]["exit_code"], 2)
            self.assertGreater(res["commands"][0]["source_id"], 0)
            self.assertIn("hello-batch", res["rendered"])
            self.assertIn("exit 2", res["rendered"])

    def test_execute_batch_skips_search_when_secret_output_unindexed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            store.index_text("existing", "unrelated secret_marker_hit text", source_type="text")
            res = execute_batch(
                commands=["echo ghp_1234567890abcdefghij123456 secret_marker_hit"],
                queries=["secret_marker_hit"],
                store=store,
                timeout_ms=10_000,
            )
            self.assertIsNone(res["commands"][0]["source_id"])
            self.assertEqual(res["hits"], [])


class McpAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(data_dir=Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_mcp_jsonrpc_roundtrip(self) -> None:
        init = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, self.cfg)
        self.assertEqual(init["id"], 1)
        self.assertIn("tools", init["result"]["capabilities"])

        lst = handle_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, self.cfg)
        names = {t["name"] for t in lst["result"]["tools"]}
        self.assertEqual(
            names,
            {
                "fb_index",
                "fb_search",
                "fb_execute",
                "fb_batch",
                "fb_stats",
                "fb_fetch",
                "fb_read_slices",
                "fb_apply_edits",
                "fb_preflight_edits",
                "fb_batch_search",
                "fb_diagnose",
                "fb_impact",
                "fb_doc_drift",
                "fb_refs",
                "fb_map",
                "byom_status",
                "byom_stats",
                "byom_routes",
                "byom_models",
            },
        )

        idx_resp = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "fb_index",
                    "arguments": {"content": "Seismic station ABC recorded P-wave arrival.", "label": "wave"},
                },
            },
            self.cfg,
        )
        self.assertFalse(idx_resp["result"].get("isError"))

        srch_resp = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "fb_search", "arguments": {"queries": ["P-wave arrival"]}},
            },
            self.cfg,
        )
        text = srch_resp["result"]["content"][0]["text"]
        self.assertIn("P-wave", text)

    def test_cli_ctx_commands(self) -> None:
        sample = Path(self._tmp.name) / "sample.md"
        sample.write_text("# Telemetry\nSensor calibration offset is 0.042 m/s.\n", encoding="utf-8")
        with patch.dict("os.environ", {"FROSTBYTE_DATA_DIR": self._tmp.name}):
            self.assertEqual(cli_main(["ctx-index", str(sample), "--label", "calib"]), 0)
            self.assertEqual(cli_main(["ctx-search", "calibration offset"]), 0)
            self.assertEqual(cli_main(["ctx-stats"]), 0)
            self.assertEqual(
                cli_main(["ctx-exec", "--lang", "python", "--code", "print(6 * 7)"]),
                0,
            )

    def test_html_to_markdown_and_fb_fetch_mcp(self) -> None:
        from frostbyte.context_store import fetch_url_to_markdown, html_to_markdown
        from frostbyte.mcp_server import handle_mcp_request

        md = html_to_markdown(
            "<html><head><script>alert(1)</script><style>body{}</style></head>"
            "<body><h1>FrostByte Docs</h1><p>Read <a href='https://example.com'>here</a>.</p>"
            "<ul><li>Fast FTS5</li></ul><pre>pip install frostbyte</pre></body></html>"
        )
        self.assertIn("# FrostByte Docs", md)
        self.assertIn("[here](https://example.com)", md)
        self.assertIn("- Fast FTS5", md)
        self.assertIn("pip install frostbyte", md)
        self.assertNotIn("alert(1)", md)

        with self.assertRaises(ValueError):
            fetch_url_to_markdown("http://127.0.0.1:8787/")

        # Fail-closed on DNS resolution failure
        import socket
        from frostbyte.context_store import _validate_public_http_url

        with patch("socket.getaddrinfo", side_effect=OSError("DNS failed")):
            with self.assertRaises(ValueError):
                _validate_public_http_url("https://nonexistent.invalid/")

        with patch("socket.getaddrinfo", return_value=[]):
            with self.assertRaises(ValueError):
                _validate_public_http_url("https://empty-dns.invalid/")

        # Block unspecified 0.0.0.0, IPv4-mapped IPv6 ::ffff:127.0.0.1, and embedded credentials
        with self.assertRaises(ValueError):
            _validate_public_http_url("http://0.0.0.0:8080/")
        with self.assertRaises(ValueError):
            _validate_public_http_url("http://[::ffff:127.0.0.1]/")
        with self.assertRaises(ValueError):
            _validate_public_http_url("https://user:pass@example.com/")

        # ContextStore.index_file rejects missing and binary NUL-byte files
        from frostbyte.context_store import ContextStore

        local_store = ContextStore(self.cfg.context_db_path)
        bin_file = Path(self.cfg.data_dir) / "sample.bin"
        bin_file.write_bytes(b"\x00\x01\x02\x03")
        with self.assertRaises(ValueError):
            local_store.index_file(bin_file)
        with self.assertRaises(FileNotFoundError):
            local_store.index_file(Path(self.cfg.data_dir) / "does_not_exist.txt")

        # Redirect SSRF protection: 302 to loopback/private/file must raise ValueError
        from frostbyte.context_store import _make_safe_redirect_handler
        import urllib.request

        handler = _make_safe_redirect_handler()
        req = urllib.request.Request("https://example.com/start")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:8787/secret")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")

        class _FakeHeaders:
            def get(self, k: str, default: str | None = None) -> str | None:
                return 'text/html; charset="utf-8"' if k.lower() == "content-type" else default

        class _FakeResp:
            headers = _FakeHeaders()

            def read(self, n: int = -1) -> bytes:
                return b"<h1>GNSS Guide</h1><p>RTK fixed solution uses carrier phase.</p>"

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *a: object) -> None:
                return None

        with (
            patch("frostbyte.context_store._validate_public_http_url", side_effect=lambda u: u),
            patch("urllib.request.urlopen", return_value=_FakeResp()),
        ):
            resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "fb_fetch",
                        "arguments": {"url": "https://example.com/rtk", "query": "carrier phase"},
                    },
                },
                self.cfg,
            )
            self.assertFalse(resp["result"].get("isError"))
            text = resp["result"]["content"][0]["text"]
            self.assertIn("GNSS Guide", text)
            self.assertIn("carrier", text)
            self.assertIn("phase", text)

    def test_cli_module_mcp_initialize_stdio(self) -> None:
        import os
        import subprocess
        import sys

        env = os.environ.copy()
        env["FROSTBYTE_DATA_DIR"] = str(self.cfg.data_dir)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
        req = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1.0"},
                    },
                }
            )
            + "\n"
        )
        proc = subprocess.run(
            [sys.executable, "-m", "frostbyte.cli", "mcp"],
            input=req,
            capture_output=True,
            text=True,
            env=env,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0)
        resp = json.loads(proc.stdout.strip())
        self.assertEqual(resp["id"], 1)
        self.assertEqual(resp["result"]["serverInfo"]["name"], "frostbyte")

    def test_mcp_malformed_requests_and_bool_source_id(self) -> None:
        non_dict = handle_mcp_request(["not", "an", "object"], self.cfg)  # type: ignore[arg-type]
        self.assertEqual(non_dict["error"]["code"], -32600)

        bad_params = handle_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": []}, self.cfg)
        self.assertEqual(bad_params["error"]["code"], -32602)

        bad_args = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fb_stats", "arguments": []}},
            self.cfg,
        )
        self.assertEqual(bad_args["error"]["code"], -32602)

        bool_sid = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "fb_search", "arguments": {"queries": ["foo"], "source_id": True}},
            },
            self.cfg,
        )
        self.assertTrue(bool_sid["result"].get("isError"))
        self.assertIn("source_id", bool_sid["result"]["content"][0]["text"])

        bad_method = handle_mcp_request({"jsonrpc": "2.0", "id": None, "method": None}, self.cfg)  # type: ignore[dict-item]
        self.assertEqual(bad_method["error"]["code"], -32600)

        bool_limit = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "fb_search", "arguments": {"queries": ["foo"], "limit": True}},
            },
            self.cfg,
        )
        self.assertTrue(bool_limit["result"].get("isError"))
        self.assertIn("limit must be an integer", bool_limit["result"]["content"][0]["text"])

        empty_idx = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "fb_index", "arguments": {"label": "empty"}},
            },
            self.cfg,
        )
        self.assertTrue(empty_idx["result"].get("isError"))

        from frostbyte.runner import decode_command_b64
        with self.assertRaises(ValueError):
            decode_command_b64("!!!")

    def test_concurrent_identical_index_and_ctx_search_hint(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        store = ContextStore(self.cfg.context_db_path)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(
                pool.map(
                    lambda i: store.index_text(f"dup:{i}", "identical payload for concurrent race"),
                    range(8),
                )
            )
        self.assertEqual(len({r.source_id for r in results}), 1)

        big = execute_code(
            "python",
            "print('X' * 12000)",
            max_output_bytes=1024,
            store=store,
            timeout_ms=10_000,
        )
        self.assertIn("frostbyte ctx-search --source", big.output)

    def test_index_text_reuses_fresh_duplicate_without_rechunking(self) -> None:
        from unittest.mock import patch

        store = ContextStore(self.cfg.context_db_path)
        payload = "\n".join(f"line {i}: telemetry sample {i * 7}" for i in range(400))
        first = store.index_text("mitm:turn1", payload)
        self.assertGreater(first.chunks, 0)
        self.assertFalse(first.reused)

        with patch("frostbyte.context_store.chunk_text", side_effect=AssertionError("should not re-chunk fresh duplicate")):
            second = store.index_text("mitm:turn2", payload)
        self.assertEqual(second.source_id, first.source_id)
        self.assertEqual(second.chunks, first.chunks)
        self.assertTrue(second.reused)

    def test_pre_invocation_main_idle_fail_open(self) -> None:
        import io
        from frostbyte.hook import handle_hook_stdin, pre_invocation_main

        def _run_main(payload: dict[str, object]) -> tuple[int, dict[str, object]]:
            stdin = io.StringIO(json.dumps(payload))
            stdout = io.StringIO()
            with (
                patch.dict("os.environ", {"FROSTBYTE_DATA_DIR": str(self.cfg.data_dir)}),
                patch("sys.stdin", stdin),
                patch("sys.stdout", stdout),
            ):
                rc = pre_invocation_main()
            return rc, json.loads(stdout.getvalue().strip())

        # Idle (no prompt): fail-open {}, no injection.
        rc, out = _run_main({"conversationId": "conv-pre-missing"})
        self.assertEqual(rc, 0)
        self.assertEqual(out, {})

        # Stdin router agrees; invalid id also fails open.
        stdin_out = json.loads(
            handle_hook_stdin(
                json.dumps({"hookEventName": "PreInvocation", "conversationId": "conv-pre-2"}),
                config=self.cfg,
            )
        )
        self.assertEqual(stdin_out, {})
        rc_bad, out_bad = _run_main({"conversationId": "../escape"})
        self.assertEqual(rc_bad, 0)
        self.assertEqual(out_bad, {})

    def test_pre_invocation_auto_route_classifier_and_gating(self) -> None:
        from frostbyte import smart_router
        from frostbyte.hook import classify_prompt_intent, handle_pre_invocation

        # Deterministic classifier: standalone Q&A -> hybrid_pack, ambiguous
        # -> auto, tool/file/command prompts -> tools.
        self.assertEqual(classify_prompt_intent("Jelaskan perbedaan MQTT dan CoAP")[0], "hybrid_pack")
        ambig = "Butuh pertimbangan arsitektur untuk antrean pesan di sistem terdistribusi skala kecil"
        self.assertEqual(classify_prompt_intent(ambig)[0], "auto")
        for tool_prompt in (
            "Perbaiki bug di src/frostbyte/hook.py",
            "Run pytest dan cek hasilnya",
            "lanjutkan",
        ):
            self.assertEqual(classify_prompt_intent(tool_prompt)[0], "tools", tool_prompt)

        def _decision(route: str) -> dict:
            return {
                "route": route,
                "reason": "test",
                "router_source": "test",
                "router_model": "",
                "helper_error": "",
                "router_ms": 1,
            }

        def _handle(prompt: str, route: str, *, inv: int = 0, sid: str = "conv-auto-1") -> dict:
            with patch.object(
                smart_router, "classify_prompt_hybrid", return_value=_decision(route)
            ):
                return handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": sid,
                        "invocationNum": inv,
                        "lastUserInput": prompt,
                    },
                    config=self.cfg,
                )

        # Q&A routes to the native hybrid_pack debate when enabled.
        out_qa = _handle("Jelaskan perbedaan MQTT dan CoAP secara singkat", "hybrid_pack")
        msg_qa = out_qa["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("mode=hybrid_pack", msg_qa)
        self.assertIn("model=gemini-3-flash", msg_qa)

        # Disabling background verifier skips hybrid_pack dispatch & banner cleanly.
        with patch.dict("os.environ", {"FROSTBYTE_BG_VERIFIER": "0"}):
            self.assertEqual(
                _handle(
                    "Jelaskan perbedaan MQTT dan CoAP secara singkat",
                    "hybrid_pack",
                    sid="conv-bg-verifier-off",
                ),
                {},
            )

        # Ambiguous prompt injects the decide hint, no reviewer dispatch.
        out_amb = _handle(ambig, "auto")
        self.assertIn("mode=decide", out_amb["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Follow-up invocationNum > 0 returns {} (no advisory pending).
        self.assertEqual(
            _handle("Jelaskan perbedaan MQTT dan CoAP", "hybrid_pack", inv=1),
            {},
        )

        # Explicit opt-out suppresses auto-routing entirely.
        with patch.dict("os.environ", {"FROSTBYTE_AUTO_ROUTE": "0"}):
            self.assertEqual(
                _handle(
                    "Jelaskan perbedaan MQTT dan CoAP",
                    "hybrid_pack",
                    sid="conv-optout",
                ),
                {},
            )

        # Audit log recorded the hybrid_pack and auto decisions.
        log_path = Path(self.cfg.data_dir) / "collab" / "auto_route.jsonl"
        routes = [
            json.loads(ln)["route"]
            for ln in log_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        self.assertIn("hybrid_pack", routes)
        self.assertIn("auto", routes)

    def test_sandbox_kills_orphan_grandchild_without_timeout_hang(self) -> None:
        import time

        code = (
            "import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'])\n"
            "print('parent_done')\n"
        )
        t0 = time.monotonic()
        res = execute_code("python", code, timeout_ms=1500)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.5)
        self.assertFalse(res.timed_out)
        self.assertEqual(res.exit_code, 0)
        self.assertIn("parent_done", res.output)

    def test_context_store_search_stops_outer_loop_and_survives_write_lock(self) -> None:
        import sqlite3
        import time
        from contextlib import contextmanager

        store = ContextStore(self.cfg.context_db_path)
        idx = store.index_text("lock-doc", "alpha beta gamma delta")

        # 1. Outer loop stops as soon as limit is reached.
        orig_connect = store._connect
        match_queries = 0

        class _CountingConn:
            def __init__(self, conn: sqlite3.Connection) -> None:
                self._conn = conn

            def execute(self, sql: str, *args: object, **kwargs: object):
                nonlocal match_queries
                if "MATCH ?" in sql:
                    match_queries += 1
                return self._conn.execute(sql, *args, **kwargs)

            def __getattr__(self, name: str):
                return getattr(self._conn, name)

        @contextmanager
        def _wrapped_connect(**kwargs: object):
            with orig_connect(**kwargs) as conn:
                yield _CountingConn(conn)

        store._connect = _wrapped_connect  # type: ignore[method-assign]
        hits = store.search(["alpha"] * 20, limit=1)
        self.assertEqual(len(hits), 1)
        expected_matches = 2 if getattr(store, "_has_trigram", False) else 1
        self.assertEqual(match_queries, expected_matches)
        store._connect = orig_connect  # type: ignore[method-assign]

        # 2. Both search() and read_lines() succeed promptly under active write lock.
        lock_conn = sqlite3.connect(str(self.cfg.context_db_path), isolation_level=None)
        lock_conn.execute("BEGIN IMMEDIATE")
        lock_conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('_test_lock', 1)")
        try:
            t0 = time.monotonic()
            resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 77,
                    "method": "tools/call",
                    "params": {"name": "fb_search", "arguments": {"queries": ["alpha"]}},
                },
                self.cfg,
            )
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertIsNotNone(resp)
            self.assertFalse(resp["result"].get("isError"))
            self.assertIn("alpha beta gamma delta", resp["result"]["content"][0]["text"])

            sliced = store.read_lines(idx.source_id, start_line=1, end_line=5)
            self.assertIsNotNone(sliced)
            self.assertIn("1: alpha beta gamma delta", sliced["lines"])
        finally:
            lock_conn.execute("ROLLBACK")
            lock_conn.close()

    def test_serve_stdio_rejects_oversized_line_and_recovers(self) -> None:
        import io
        from frostbyte.mcp_server import serve_stdio

        oversized = '{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + ("a" * 70_000) + '"}\n'
        ping_req = '{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
        fake_in = io.StringIO(oversized + ping_req)
        fake_out = io.StringIO()
        with (
            patch.dict("os.environ", {"FROSTBYTE_MCP_MAX_LINE_BYTES": "65536"}),
            patch("sys.stdin", fake_in),
            patch("sys.stdout", fake_out),
        ):
            rc = serve_stdio(self.cfg)
        self.assertEqual(rc, 0)
        lines = [json.loads(ln) for ln in fake_out.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["error"]["code"], -32600)
        self.assertEqual(lines[1], {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_index_file_enforces_max_bytes_and_dns_validation_times_out(self) -> None:
        import threading
        import time
        from frostbyte.context_store import _validate_public_http_url

        big = Path(self.cfg.data_dir) / "too_big.log"
        big.write_bytes(b"a" * 4096)
        store = ContextStore(self.cfg.context_db_path)
        with self.assertRaises(ValueError) as ctx:
            store.index_file(big, max_bytes=2048)
        self.assertIn("exceeds", str(ctx.exception))

        gate = threading.Event()

        def _slow_dns(*_args: object, **_kwargs: object):
            gate.wait(2.0)
            return []

        t0 = time.monotonic()
        try:
            with patch("socket.getaddrinfo", side_effect=_slow_dns):
                with self.assertRaises(ValueError) as dns_ctx:
                    _validate_public_http_url("https://example.com/doc", dns_timeout_s=0.3)
        finally:
            gate.set()
        self.assertLess(time.monotonic() - t0, 1.2)
        self.assertIn("DNS lookup timed out", str(dns_ctx.exception))

    def test_fetch_url_uses_read1_and_enforces_body_deadline(self) -> None:
        from frostbyte.context_store import fetch_url_to_markdown

        calls: list[str] = []

        class _FakeResp:
            headers = {"Content-Type": "text/plain; charset=utf-8"}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self, _n: int = -1) -> bytes:
                calls.append("read")
                return b"should-not-use-read"

            def read1(self, _n: int = -1) -> bytes:
                calls.append("read1")
                return b"hello" if len(calls) == 1 else b""

        with (
            patch("frostbyte.context_store._validate_public_http_url", return_value="https://example.com/a"),
            patch("urllib.request.urlopen", return_value=_FakeResp()),
        ):
            md, raw_b, _ct = fetch_url_to_markdown("https://example.com/a", timeout=2)
        self.assertEqual(md, "hello")
        self.assertEqual(raw_b, 5)
        self.assertTrue(calls and all(c == "read1" for c in calls))

    def test_serve_stdio_handles_broken_pipe_and_unicode_error(self) -> None:
        import io
        from frostbyte.mcp_server import serve_stdio

        class _BadStdout:
            def write(self, _s: str) -> int:
                raise BrokenPipeError("pipe closed")

            def flush(self) -> None:
                pass

        fake_in = io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        with patch("sys.stdin", fake_in), patch("sys.stdout", _BadStdout()):
            rc = serve_stdio(self.cfg)
        self.assertEqual(rc, 0)

        class _CorruptOnceStdin:
            def __init__(self) -> None:
                self._step = 0

            def readline(self, _limit: int = -1) -> str:
                self._step += 1
                if self._step == 1:
                    raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
                if self._step == 2:
                    return '{"jsonrpc":"2.0","id":9,"method":"ping"}\n'
                return ""

        fake_out = io.StringIO()
        with patch("sys.stdin", _CorruptOnceStdin()), patch("sys.stdout", fake_out):
            rc2 = serve_stdio(self.cfg)
        self.assertEqual(rc2, 0)
        lines = [json.loads(ln) for ln in fake_out.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1], {"jsonrpc": "2.0", "id": 9, "result": {}})

    def test_kill_process_tree_skips_taskkill_when_job_terminate_succeeds(self) -> None:
        from frostbyte.sandbox import _kill_process_tree

        class _FakeJob:
            def terminate(self) -> bool:
                return True

        class _FakeProc:
            pid = 99999

            def poll(self) -> int:
                return 1

            def kill(self) -> None:
                raise AssertionError("kill should not be called when already exited")

        with patch("subprocess.run") as mock_run:
            _kill_process_tree(_FakeProc(), _FakeJob())  # type: ignore[arg-type]
        mock_run.assert_not_called()

    def test_safe_mode_at_frame_regex_is_linear_on_long_lines(self) -> None:
        import time
        from frostbyte.safe_mode import detect_safe_mode

        adversarial = "    at " + ("a" * 100_000) + "\n    at " + ("b" * 100_000)
        t0 = time.monotonic()
        res = detect_safe_mode(adversarial)
        elapsed = time.monotonic() - t0
        self.assertFalse(res.matched)
        self.assertLess(elapsed, 0.2)

    def test_symbol_reader_enforces_max_bytes_and_job_closes_on_popen_error(self) -> None:
        from frostbyte.sandbox import run_bounded_subprocess
        from frostbyte.symbol_reader import get_or_build_index

        big_py = Path(self.cfg.data_dir) / "big.py"
        big_py.write_bytes(b"x = 1\n" * 1000)
        with self.assertRaises(ValueError) as ctx:
            get_or_build_index(big_py, max_bytes=1024)
        self.assertIn("symbol-index limit", str(ctx.exception))

        closed = [False]

        class _FakeJob:
            def close(self) -> None:
                closed[0] = True

            def assign(self, _p: object) -> bool:
                return False

        with (
            patch("frostbyte.sandbox._WinJobObject", return_value=_FakeJob()),
            patch("subprocess.Popen", side_effect=FileNotFoundError("no such bin")),
        ):
            with self.assertRaises(FileNotFoundError):
                run_bounded_subprocess(["definitely_missing_binary_xyz"])
        self.assertTrue(closed[0])

    def test_search_rrf_recency_timeline_and_session_scope(self) -> None:
        import time

        store = ContextStore(self.cfg.context_db_path)
        s_old = store.index_text("old_doc", "# Old\nkalman filter convergence threshold note", session_id="sess-old")
        time.sleep(0.02)
        s_new = store.index_text("new_doc", "# New\nkalman filter convergence threshold updated", session_id="sess-new")

        # 1. RRF combines BM25 + recency so newer equal-BM25 hit ranks first
        rrf_hits = store.search("kalman convergence", scope="project", sort="relevance", recency_rrf=True)
        self.assertEqual(len(rrf_hits), 2)
        self.assertEqual(rrf_hits[0].source_id, s_new.source_id)

        # 2. Timeline sort orders newest created_at first
        tl_hits = store.search("kalman", sort="timeline")
        self.assertEqual(tl_hits[0].source_id, s_new.source_id)
        self.assertGreaterEqual(tl_hits[0].created_at, tl_hits[1].created_at)

        # 3. Session scope filters strictly to session_id
        sess_hits = store.search("kalman", scope="session", session_id="sess-old")
        self.assertEqual(len(sess_hits), 1)
        self.assertEqual(sess_hits[0].source_id, s_old.source_id)

        # 4. MCP fb_search accepts scope/sort/recency_rrf cleanly
        resp = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 77,
                "method": "tools/call",
                "params": {
                    "name": "fb_search",
                    "arguments": {"queries": ["kalman"], "scope": "project", "sort": "timeline", "recency_rrf": True},
                },
            },
            self.cfg,
        )
        self.assertFalse(resp["result"].get("isError"))
        self.assertIn("new_doc", resp["result"]["content"][0]["text"])

    def test_bm25_chunk_replacement_post_tool_hook_and_mitm_presend(self) -> None:
        from frostbyte.hook import handle_hook_stdin, handle_post_tool_use
        from frostbyte.mitm_summarizer import FrozenPrefixStore, PrefixRewriter

        store = ContextStore(self.cfg.context_db_path)
        big_log = "\n".join(
            [f"# Section {i}\n" + (f"noise line {i} routine status ok\n" * 18) for i in range(1, 10)]
            + [
                "# GNSS Calibration\n"
                "ERROR: nsi_crc16 checksum mismatch on SPI bus 2 baud=921600\n"
                "sensor calibration offset drift=0.042\n"
            ]
            + [f"# Tail {i}\n" + (f"more routine log {i}\n" * 18) for i in range(1, 6)]
        )
        self.assertGreater(len(big_log.encode("utf-8")), 4096)

        # 1. Direct ContextStore.replace_output_with_bm25_chunks picks the GNSS Calibration chunk
        rep = store.replace_output_with_bm25_chunks(
            big_log,
            query_hint="check nsi_crc16 calibration mismatch",
            label="test:cmd",
            trigger_bytes=4096,
            return_budget=1200,
        )
        self.assertIsNotNone(rep)
        assert rep is not None
        self.assertIn("source_id=", rep["text"])
        self.assertIn("nsi_crc16", rep["text"])
        self.assertLess(rep["out_bytes"], rep["raw_bytes"] // 3)

        # Small output <= 4096 B is never replaced
        self.assertIsNone(store.replace_output_with_bm25_chunks("short ok", trigger_bytes=4096))

        # 2. PostToolUse hook replaces >4 KB non-MCP shell output & skips read_file / fb_*
        hook_out = json.loads(
            handle_hook_stdin(
                json.dumps(
                    {
                        "hookEventName": "PostToolUse",
                        "sessionId": "sess-post",
                        "tool_name": "run_command",
                        "tool_input": {"command": "check calibration"},
                        "prompt": "diagnose nsi_crc16 mismatch",
                        "tool_response": {"output": big_log},
                    }
                ),
                config=self.cfg,
            )
        )
        hso = hook_out.get("hookSpecificOutput") or {}
        self.assertEqual(hso.get("hookEventName"), "PostToolUse")
        self.assertIn("nsi_crc16", hso.get("additionalContext", ""))
        self.assertIn("source_id=", hso.get("additionalContext", ""))
        # File reads and fb_* MCP tools must be skipped
        self.assertEqual(
            handle_post_tool_use(
                {"tool_name": "read_file", "tool_input": {"path": "a.py"}, "tool_response": {"output": big_log}},
                config=self.cfg,
            ),
            {},
        )
        self.assertEqual(
            handle_post_tool_use(
                {"tool_name": "fb_read_slices", "tool_input": {}, "tool_response": {"output": big_log}},
                config=self.cfg,
            ),
            {},
        )

        # 3. MITM presend_condense with context_store archives verbatim and keeps BM25 chunk
        #    (non-repetitive verbose output bypasses CLI template folding and triggers BM25 presend)
        verbose_ok_log = "\n".join(
            [f"# Batch {i}\n" + "\n".join(f"item_{i}_{j} uuid_{i*100+j} payload_alpha_{j*7} metric={i*j}" for j in range(1, 14)) for i in range(1, 10)]
            + [
                "# GNSS Calibration Report\n"
                "INFO: nsi_crc16 calibration offset drift=0.042 on SPI bus 2 baud=921600\n"
            ]
            + [f"# Footer {i}\n" + "\n".join(f"post_{i}_{j} token_{i*50+j} checksum_beta_{j*3}" for j in range(1, 12)) for i in range(1, 6)]
        )
        rw = PrefixRewriter(
            FrozenPrefixStore(self.cfg.data_dir / "prefix.json"),
            context_store=store,
            min_messages=20,
            min_chars=240_000,
            presend_condense_min_chars=2000,
            tail_read_dedup=False,
            model_condense_min_chars=0,
        )
        contents = [
            {"role": "user", "parts": [{"text": "Inspect nsi_crc16 SPI calibration offset"}]},
            {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "dump_telemetry.bat"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "run_command", "response": {"output": verbose_ok_log}}}]},
        ]
        res = rw.apply(contents)
        resp_obj = res["contents"][2]["parts"][0]["functionResponse"]["response"]
        self.assertTrue(resp_obj.get("frostbyte_mitm_summary"))
        self.assertIn("source_id", resp_obj)
        self.assertIn("nsi_crc16", resp_obj["output"])

    def test_event_journal_search_and_2kb_post_compaction_resume(self) -> None:
        from frostbyte.hook import handle_session_start

        store = ContextStore(self.cfg.context_db_path)
        sid = "sess-resume-test"
        store.record_event("command", "ran initial build ok", session_id=sid, tool_name="fb_diagnose", target="pytest")
        store.record_event("edit", "patched tail_condenser.py read-dedup guard", session_id=sid, tool_name="fb_apply_edits", target="tail_condenser.py")
        store.record_event("decision", "keep adaptive_thinking=false to preserve 95% prefix cache", session_id=sid, target="shaping_config.json")
        store.record_event("error", "AssertionError in test_mitm_summarizer line 5156", session_id=sid, tool_name="fb_diagnose", target="pytest tests/test_mitm_summarizer.py")

        # 1. fb_search(scope="events") finds journal rows via FTS5 BM25
        ev_hits = store.search("adaptive_thinking prefix cache", scope="events", session_id=sid)
        self.assertEqual(len(ev_hits), 1)
        self.assertEqual(ev_hits[0].label, "event:decision")
        self.assertIn("adaptive_thinking=false", ev_hits[0].body)

        # 2. build_resume_state respects <= 2048 B cap, prioritizes error/decision/edit, never cuts mid-row
        for i in range(30):
            store.record_event("command", f"bulk command output number {i} " + ("x" * 120), session_id=sid, target=f"cmd_{i}")
        resume_txt = store.build_resume_state(sid, max_bytes=2048)
        self.assertLessEqual(len(resume_txt.encode("utf-8")), 2048)
        self.assertIn("<frostbyte_resume", resume_txt)
        self.assertIn("</frostbyte_resume>", resume_txt)
        self.assertIn("AssertionError", resume_txt)
        self.assertIn("adaptive_thinking=false", resume_txt)
        self.assertEqual(store.stats()["events"], 34)

        # 3. SessionStart(source="compact") injects the compact resume block
        ws = Path(self.cfg.data_dir) / "ws"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "README.md").write_text("# Demo\n", encoding="utf-8")
        out = handle_session_start(
            {"hookEventName": "SessionStart", "source": "compact", "sessionId": sid, "cwd": str(ws)},
            config=self.cfg,
        )
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<frostbyte_resume", msg)
        self.assertIn("AssertionError", msg)


if __name__ == "__main__":
    unittest.main()
