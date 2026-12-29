"""Tests for incremental AST/structural symbol indexer and O(1) byte-offset reader."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

import tests._path  # noqa: F401
from frostbyte.symbol_reader import build_index_from_bytes, extract_symbol, format_outline, get_or_build_index


def test_python_bom_symbols_keep_raw_spans_and_rebuild_old_cache(tmp_path: Path) -> None:
    source = tmp_path / "fixture.py"
    index_dir = tmp_path / "index"
    raw = b"\xef\xbb\xbfdef first():\r\n    return 1\r\n\r\ndef second():\r\n    return 2\r\n"
    source.write_bytes(raw)
    disk = get_or_build_index(source, index_dir=index_dir)
    memory = build_index_from_bytes(source, raw)
    assert disk.symbols == memory.symbols
    first, second = disk.symbols
    assert (first.name, first.start_line, first.end_line) == ("first", 1, 2)
    assert first.sig == "def first()"
    assert raw[first.start_byte:first.end_byte] == raw[:raw.index(b"\r\n\r\n") + 2]
    assert raw[second.start_byte:second.end_byte] == b"def second():\r\n    return 2\r\n"

    cache_file, = index_dir.glob("*.json")
    stale = json.loads(cache_file.read_text(encoding="utf-8"))
    stale.update(parser_version=10, symbols=[])
    cache_file.write_text(json.dumps(stale), encoding="utf-8")
    rebuilt = get_or_build_index(source, index_dir=index_dir)
    assert not rebuilt.cache_hit
    assert rebuilt.symbols == disk.symbols
    assert get_or_build_index(source, index_dir=index_dir).cache_hit


def test_powershell_outline_cache_tracks_content(tmp_path: Path) -> None:
    source = tmp_path / "fixture.ps1"
    index_dir = tmp_path / "index"
    source.write_bytes(b"# function Get-Decoy {}\nfunction Get-First {}\n")
    original_stat = source.stat()
    first = get_or_build_index(source, index_dir=index_dir)
    assert [symbol.name for symbol in first.symbols] == ["Get-First"]

    os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 2_000_000_000))
    touched = get_or_build_index(source, index_dir=index_dir)
    assert touched.cache_hit
    assert touched.sha256 == first.sha256

    source.write_bytes(b"# function Get-Decoy {}\nfunction Get-Other {}\n")
    os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    assert source.stat().st_size == original_stat.st_size
    assert source.stat().st_mtime_ns == original_stat.st_mtime_ns
    edited = get_or_build_index(source, index_dir=index_dir)
    assert not edited.cache_hit
    assert edited.sha256 != first.sha256
    assert [symbol.name for symbol in edited.symbols] == ["Get-Other"]


class TestSymbolReader(unittest.TestCase):
    def test_python_outline_and_incremental_cache_hit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            idx_dir = tmp_path / "idx"
            py_file = tmp_path / "sample.py"
            py_file.write_text(
                (
                    "# header comment\n"
                    "class Alpha:\n"
                    "    def run(self) -> str:\n"
                    "        return 'alpha'\n\n"
                    "@staticmethod\n"
                    "def helper(x: int) -> int:\n"
                    "    return x + 1\n\n"
                    "async def fetch() -> None:\n"
                    "    return None\n"
                ),
                encoding="utf-8",
            )

            code1, out1, raw_b1, _, hit1 = format_outline(py_file, index_dir=idx_dir)
            self.assertEqual(code1, 0)
            self.assertFalse(hit1)
            self.assertGreater(raw_b1, 0)
            self.assertIn("cache=miss", out1)
            self.assertIn("class|Alpha|2-4|", out1)
            self.assertIn("method|Alpha.run|3-4|", out1)
            self.assertIn("def|helper|6-8|", out1)
            self.assertIn("async_def|fetch|10-11|", out1)

            # Second read hits sha256 index cache without re-parsing
            code2, out2, _, _, hit2 = format_outline(py_file, index_dir=idx_dir)
            self.assertEqual(code2, 0)
            self.assertTrue(hit2)
            self.assertIn("cache=hit", out2)

            # Modify file -> sha256 changes -> cache invalidates automatically
            py_file.write_text(py_file.read_text(encoding="utf-8") + "\ndef added(): pass\n", encoding="utf-8")
            code3, out3, _, _, hit3 = format_outline(py_file, index_dir=idx_dir)
            self.assertEqual(code3, 0)
            self.assertFalse(hit3)
            self.assertIn("def|added|", out3)

    def test_extract_symbol_crlf_unicode_and_decorators(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            idx_dir = tmp_path / "idx"
            py_file = tmp_path / "unicode_crlf.py"
            # Write explicit CRLF bytes + multi-byte UTF-8 emoji/symbols
            raw = (
                "# banner — café\r\n"
                "def first():\r\n"
                "    return 'αβγ'\r\n\r\n"
                "@property\r\n"
                "def target(self) -> str:\r\n"
                "    # → exact byte offset\r\n"
                "    return '🚀 ok'\r\n\r\n"
                "def last():\r\n"
                "    return 42\r\n"
            ).encode("utf-8")
            py_file.write_bytes(raw)

            code, out, raw_b, out_b, hit = extract_symbol(py_file, "target", index_dir=idx_dir)
            self.assertEqual(code, 0)
            self.assertFalse(hit)
            self.assertEqual(raw_b, len(raw))
            self.assertLess(out_b, raw_b + 80)
            self.assertIn("@property", out)
            self.assertIn("def target(self) -> str:", out)
            self.assertIn("return '🚀 ok'", out)
            self.assertNotIn("def first()", out)
            self.assertNotIn("def last()", out)

            # Second call hits cached byte-offset index
            code2, out2, _, _, hit2 = extract_symbol(py_file, "target", index_dir=idx_dir)
            self.assertEqual(code2, 0)
            self.assertTrue(hit2)
            self.assertIn("cache=hit", out2)

    def test_ambiguous_and_missing_symbol_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            py_file = Path(tmp) / "dup.py"
            py_file.write_text(
                "class A:\n    def work(self):\n        return 1\n"
                "class B:\n    def work(self):\n        return 2\n",
                encoding="utf-8",
            )
            code, out, _, _, _ = extract_symbol(py_file, "work")
            self.assertEqual(code, 1)
            self.assertIn("ambiguous symbol", out)
            self.assertIn("A.work", out)
            self.assertIn("B.work", out)

            code_ok, out_ok, _, _, _ = extract_symbol(py_file, "B.work")
            self.assertEqual(code_ok, 0)
            self.assertIn("return 2", out_ok)

            code_miss, out_miss, _, _, _ = extract_symbol(py_file, "nonexistent")
            self.assertEqual(code_miss, 1)
            self.assertIn("not found", out_miss)

    def test_typescript_and_markdown_structural_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ts_file = tmp_path / "mod.ts"
            ts_file.write_text(
                "export interface Item { id: number; }\n"
                "export async function loadItems(n: number) {\n"
                "  return Array.from({ length: n });\n"
                "}\n",
                encoding="utf-8",
            )
            code_ts, out_ts, _, _, _ = format_outline(ts_file)
            self.assertEqual(code_ts, 0)
            self.assertIn("interface|Item|1-1|", out_ts)
            self.assertIn("function|loadItems|2-4|", out_ts)

            code_sym, sym_ts, _, _, _ = extract_symbol(ts_file, "loadItems")
            self.assertEqual(code_sym, 0)
            self.assertIn("Array.from", sym_ts)

            md_file = tmp_path / "README.md"
            md_file.write_text("# Title\nintro\n## Usage\nrun it\n", encoding="utf-8")
            code_md, out_md, _, _, _ = format_outline(md_file)
            self.assertEqual(code_md, 0)
            self.assertIn("h1|Title|1-4|", out_md)
            self.assertIn("h2|Usage|3-4|", out_md)

    def test_extract_symbol_respects_max_bytes_with_hints(self) -> None:
        from frostbyte.config import Config
        from frostbyte.runner import condense_file

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            py_file = tmp_path / "big_cls.py"
            methods = [
                f"    def method_{i}(self) -> str:\n        return '{'x' * 180}_{i}'\n"
                for i in range(30)
            ]
            py_file.write_text("class BigClass:\n" + "\n".join(methods), encoding="utf-8")

            code, out, _, out_b, _ = extract_symbol(py_file, "BigClass", max_bytes=700)
            self.assertEqual(code, 0)
            self.assertLessEqual(out_b, 700)
            self.assertIn("truncated", out)
            self.assertIn("--start", out)
            self.assertIn("--max-bytes", out)
            self.assertIn("child symbols", out)
            self.assertIn("BigClass.method_0", out)

            cfg = Config(data_dir=tmp_path / "data", max_bytes=2048)
            # Default sym_budget is >= 16 KB so medium classes (~7 KB) are returned whole in 1 call
            c_full_code, c_full_out = condense_file(py_file, config=cfg, symbol="BigClass")
            self.assertEqual(c_full_code, 0)
            self.assertNotIn("truncated", c_full_out)
            self.assertIn("def method_29", c_full_out)

            # Explicit --max-bytes 4096 still enforces truncation with pagination hints
            c_code, c_out = condense_file(py_file, config=cfg, symbol="BigClass", max_bytes=4096)
            self.assertEqual(c_code, 0)
            self.assertLessEqual(len(c_out.encode("utf-8")), 4096)
            self.assertIn("truncated", c_out)

    def test_signatures_only_symbol_and_outline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            py_file = Path(tmp) / "sigs.py"
            py_file.write_text(
                (
                    "class Service:\n"
                    "    def fetch(\n"
                    "        self,\n"
                    "        item_id: int,\n"
                    "        strict: bool = True,\n"
                    "    ) -> str:\n"
                    "        secret_body = 'do_not_include'\n"
                    "        return f'{item_id}:{strict}:{secret_body}'\n\n"
                    "    def ping(self) -> bool:\n"
                    "        return True\n"
                ),
                encoding="utf-8",
            )
            code_sym, out_sym, _, _, _ = extract_symbol(py_file, "Service", signatures_only=True)
            self.assertEqual(code_sym, 0)
            self.assertIn("[frostbyte signatures: Service", out_sym)
            self.assertIn("method|Service.fetch|2-8|def fetch( self, item_id: int, strict: bool = True, ) -> str", out_sym)
            self.assertIn("method|Service.ping|10-11|def ping(self) -> bool", out_sym)
            self.assertNotIn("do_not_include", out_sym)

            code_out, out_line, _, _, _ = format_outline(py_file, signatures_only=True)
            self.assertEqual(code_out, 0)
            self.assertIn("kind|qualname|lines|sig", out_line)
            self.assertNotIn("kind|qualname|lines|bytes|sig", out_line)

    def test_csharp_outline_symbol_extract_and_cache_version_invalidation(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            idx_dir = tmp_path / "idx"
            cs_file = tmp_path / "ADSendNativeService.cs"
            cs_file.write_text(
                (
                    "using System;\n"
                    "using System.Runtime.InteropServices;\n"
                    "using System.Threading;\n"
                    "using System.Threading.Tasks;\n\n"
                    "namespace NSIDigitizerCSW.Services;\n\n"
                    "public record PacketHeader(int Id, int Length);\n\n"
                    "public sealed partial class ADSendNativeService : IDisposable\n"
                    "{\n"
                    "    private readonly SemaphoreSlim _lock = new(1, 1);\n"
                    "    private bool _disposed;\n\n"
                    "    public delegate void PacketCallback(int code);\n\n"
                    "    public ADSendNativeService(int port)\n"
                    "    {\n"
                    "        _disposed = port < 0;\n"
                    "    }\n\n"
                    '    [DllImport("adsend.dll")]\n'
                    "    private static extern int NativeSend(IntPtr handle, byte[] buffer, int length);\n\n"
                    "    public async Task<bool> SendAsync(\n"
                    "        ReadOnlyMemory<byte> payload,\n"
                    "        CancellationToken ct = default)\n"
                    "    {\n"
                    "        if (payload.IsEmpty)\n"
                    "        {\n"
                    "            return false;\n"
                    "        }\n"
                    "        return await Task.FromResult(true);\n"
                    "    }\n\n"
                    "    public bool IsReady() => !_disposed;\n\n"
                    "    public void Dispose()\n"
                    "    {\n"
                    "        _disposed = true;\n"
                    "    }\n\n"
                    "    private struct NativeBuffer\n"
                    "    {\n"
                    "        public int Reset() => 0;\n"
                    "    }\n"
                    "}\n"
                ),
                encoding="utf-8",
            )

            code, outline, _, _, hit1 = format_outline(cs_file, index_dir=idx_dir)
            self.assertEqual(code, 0)
            self.assertFalse(hit1)
            self.assertIn("namespace|NSIDigitizerCSW.Services|", outline)
            self.assertIn("record|PacketHeader|", outline)
            self.assertIn("class|ADSendNativeService|", outline)
            self.assertIn("delegate|ADSendNativeService.PacketCallback|", outline)
            self.assertIn("ctor|ADSendNativeService.ADSendNativeService|", outline)
            self.assertIn("method|ADSendNativeService.NativeSend|", outline)
            self.assertIn("method|ADSendNativeService.SendAsync|", outline)
            self.assertIn("method|ADSendNativeService.IsReady|", outline)
            self.assertIn("method|ADSendNativeService.Dispose|", outline)
            self.assertIn("struct|ADSendNativeService.NativeBuffer|", outline)
            self.assertIn("method|ADSendNativeService.NativeBuffer.Reset|", outline)
            # Must NOT misclassify field initializers or control-flow statements as methods
            self.assertNotIn("_lock", outline)
            self.assertNotIn("|if|", outline)

            # Extract single method by qualname
            c_sym, sym_out, _, _, hit2 = extract_symbol(cs_file, "ADSendNativeService.SendAsync", index_dir=idx_dir)
            self.assertEqual(c_sym, 0)
            self.assertTrue(hit2)
            self.assertIn("public async Task<bool> SendAsync(", sym_out)
            self.assertIn("return await Task.FromResult(true);", sym_out)
            self.assertNotIn("public void Dispose()", sym_out)

            # Signatures-only on class lists child methods without bodies
            c_sig, sig_out, _, _, _ = extract_symbol(
                cs_file, "ADSendNativeService", index_dir=idx_dir, signatures_only=True
            )
            self.assertEqual(c_sig, 0)
            self.assertIn("ADSendNativeService.SendAsync", sig_out)
            self.assertNotIn("Task.FromResult", sig_out)

            # Stale cache entry without parser_version (e.g., old 0-symbol cache) must auto-invalidate
            cached_files = list(idx_dir.glob("*.json"))
            self.assertEqual(len(cached_files), 1)
            stale = json.loads(cached_files[0].read_text(encoding="utf-8"))
            stale.pop("parser_version", None)
            stale["symbols"] = []
            cached_files[0].write_text(json.dumps(stale), encoding="utf-8")

            c_re, out_re, _, _, hit_re = format_outline(cs_file, index_dir=idx_dir)
            self.assertEqual(c_re, 0)
            self.assertFalse(hit_re)
            self.assertIn("method|ADSendNativeService.SendAsync|", out_re)

    def test_outline_drops_byte_offsets_and_trims_long_sigs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            py_file = Path(tmp) / "long_sig.py"
            long_sig = (
                "def process_telemetry_payload(alpha_channel: int, beta_channel: str, "
                "gamma_threshold: float = 0.5, delta_enabled: bool = True) -> dict[str, int]:"
            )
            py_file.write_text(f"{long_sig}\n    return {{}}\n", encoding="utf-8")

            rc, out_default, _, _, _ = format_outline(py_file)
            self.assertEqual(rc, 0)
            self.assertIn("kind|qualname|lines|sig", out_default)
            self.assertNotIn("kind|qualname|lines|bytes|sig", out_default)
            self.assertIn("…", out_default)
            self.assertNotIn("delta_enabled: bool = True", out_default)

            rc_sig, out_sigs, _, _, _ = format_outline(py_file, signatures_only=True)
            self.assertEqual(rc_sig, 0)
            self.assertIn("delta_enabled: bool = True", out_sigs)

    def test_multiline_python_and_cs_signatures_include_all_params_and_return_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            py_file = Path(tmp) / "multiline_sig.py"
            py_file.write_text(
                "def render_report(\n"
                "    path: str,\n"
                "    *,\n"
                "    index_dir: str | None = None,\n"
                "    max_bytes: int = 4096,\n"
                "    signatures_only: bool = False,\n"
                "    offset: int = 0,\n"
                "    limit: int | None = None,\n"
                "    hint_style: str = 'cli',\n"
                "    display_path: str | None = None,\n"
                ") -> tuple[int, str, int, int, bool]:\n"
                "    '''Docstring.'''\n"
                "    return (0, '', 0, 0, False)\n"
                "\n"
                "def oneline(x: int) -> int: return x + 1\n"
                "def next_fn() -> None:\n"
                "    pass\n",
                encoding="utf-8",
            )
            rc_sym, out_sym, _, _, _ = extract_symbol(py_file, "render_report", signatures_only=True)
            self.assertEqual(rc_sym, 0)
            self.assertIn("display_path: str / None = None", out_sym)
            self.assertIn("-> tuple[int, str, int, int, bool]", out_sym)
            self.assertNotIn("…", out_sym)

            rc_ol, out_ol, _, _, _ = format_outline(py_file, signatures_only=True)
            self.assertEqual(rc_ol, 0)
            self.assertIn("-> tuple[int, str, int, int, bool]", out_ol)
            # Single-line suite must not swallow the following def line
            self.assertNotIn("next_fn", [ln for ln in out_ol.splitlines() if "|oneline|" in ln][0])

            # Default outline mode still trims compactly
            rc_def, out_def, _, _, _ = format_outline(py_file)
            self.assertEqual(rc_def, 0)
            self.assertIn("…", out_def)
            self.assertNotIn("display_path", out_def)

            cs_file = Path(tmp) / "MultiSig.cs"
            cs_file.write_text(
                "public class MultiSig {\n"
                "    public Task<int> SendAsync(\n"
                "        int a,\n"
                "        int b,\n"
                "        int c,\n"
                "        int d,\n"
                "        int e,\n"
                "        int f,\n"
                "        CancellationToken ct)\n"
                "    {\n"
                "        return Task.FromResult(a);\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            rc_cs, out_cs, _, _, _ = extract_symbol(cs_file, "MultiSig.SendAsync", signatures_only=True)
            self.assertEqual(rc_cs, 0)
            self.assertIn("CancellationToken ct)", out_cs)


if __name__ == "__main__":
    unittest.main()
