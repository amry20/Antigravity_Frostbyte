"""End-to-end CLI and plugin-bundle tests for AntigravityFrostByte."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import tests._path  # noqa: F401
from frostbyte.plugin_installer import install_plugin, validate_plugin_dir

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestCLIEndToEnd(unittest.TestCase):
    def _env(self, data_dir: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["FROSTBYTE_DATA_DIR"] = str(data_dir)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        return env

    def test_hook_to_exec_preserves_exit_code_and_condenses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(Path(tmp) / "data")
            env["FROSTBYTE_MAX_BYTES"] = "1200"

            # Emit 200 noisy lines + explicit failure and exit with code 3
            exe_prefix = f'& "{sys.executable}"' if os.name == "nt" else f'"{sys.executable}"'
            raw_cmd = (
                f"{exe_prefix} -c \""
                "import sys; "
                "[print(f'noise line {i} ' + 'a'*40) for i in range(200)]; "
                "print('ERROR: critical failure in test_x'); "
                "sys.exit(3)"
                '"'
            )
            hook_event = {
                "conversationId": "e2e-sess-1",
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "id": "toolu_e2e",
                    "name": "run_command",
                    "args": {"CommandLine": raw_cmd},
                },
            }
            hook_script = REPO_ROOT / "plugin" / "scripts" / "hook_entry.py"
            t0 = time.perf_counter()
            hook_proc = subprocess.run(
                [sys.executable, str(hook_script)],
                input=json.dumps(hook_event),
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            hook_ms = (time.perf_counter() - t0) * 1000
            self.assertEqual(hook_proc.returncode, 0)
            self.assertLess(hook_ms, 2000)

            decision = json.loads(hook_proc.stdout)
            self.assertEqual(decision["decision"], "allow")
            rewritten = decision["overwrite"]["CommandLine"]
            b64_cmd = rewritten.split("--b64 ", 1)[1]

            exec_proc = subprocess.run(
                [sys.executable, str(hook_script), "exec", "--sid", "e2e-sess-1", "--b64", b64_cmd],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(exec_proc.returncode, 3)
            self.assertIn("[frostbyte: condensed", exec_proc.stdout)
            self.assertIn("ERROR: critical failure in test_x", exec_proc.stdout)

            # Stats must reflect recorded execution
            stats_proc = subprocess.run(
                [sys.executable, "-m", "frostbyte", "stats", "--json"],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(stats_proc.returncode, 0)
            stats = json.loads(stats_proc.stdout)
            self.assertEqual(stats["total_commands"], 1)
            self.assertGreater(stats["total_est_tokens_saved"], 0)

    def test_read_bypass_and_flush(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = self._env(tmp_path / "data")
            env["FROSTBYTE_MAX_BYTES"] = "1000"
            sample_file = tmp_path / "sample.log"
            sample_file.write_text(
                "\n".join(f"log line {i} " + ("z" * 40) for i in range(150)),
                encoding="utf-8",
            )

            read_proc = subprocess.run(
                [sys.executable, "-m", "frostbyte", "read", str(sample_file)],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(read_proc.returncode, 0)
            self.assertIn("[frostbyte: condensed", read_proc.stdout)

            exe_prefix = f'& "{sys.executable}"' if os.name == "nt" else f'"{sys.executable}"'
            bypass_proc = subprocess.run(
                [sys.executable, "-m", "frostbyte", "bypass", "--", f'{exe_prefix} -c "print(42)"'],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(bypass_proc.returncode, 0)
            self.assertEqual(bypass_proc.stdout.strip(), "42")

            flush_proc = subprocess.run(
                [sys.executable, "-m", "frostbyte", "flush"],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(flush_proc.returncode, 0)
            self.assertIn("frostbyte flush:", flush_proc.stdout)

    def test_idempotent_command_caches_and_records_hit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(Path(tmp) / "data")
            for _ in range(2):
                proc = subprocess.run(
                    [sys.executable, "-m", "frostbyte", "exec", "--", "python", "--version"],
                    capture_output=True,
                    text=True,
                    env=env,
                    encoding="utf-8",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("Python", proc.stdout)

            stats_proc = subprocess.run(
                [sys.executable, "-m", "frostbyte", "stats", "--json"],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            stats = json.loads(stats_proc.stdout)
            self.assertEqual(stats["total_commands"], 2)
            self.assertEqual(stats["cache_hits"], 1)

    def test_plugin_bundle_install_and_self_contained_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "frostbyte"
            install_plugin(source_root=REPO_ROOT, target_dir=dest)
            self.assertEqual(validate_plugin_dir(dest), [])

            # Run hook_entry.py WITHOUT PYTHONPATH pointing to REPO_ROOT/src
            clean_env = os.environ.copy()
            clean_env.pop("PYTHONPATH", None)
            hook_event = {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "python -m pytest -q"},
                },
            }
            proc = subprocess.run(
                [sys.executable, "./scripts/hook_entry.py"],
                cwd=str(dest),
                input=json.dumps(hook_event),
                capture_output=True,
                text=True,
                env=clean_env,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["decision"], "allow")
            self.assertIn("overwrite", out)

    def test_read_outline_and_symbol_cli_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = self._env(tmp_path / "data")
            py_file = tmp_path / "app.py"
            py_file.write_text(
                "\n".join(
                    [f"CONST_{i} = {i}" for i in range(40)]
                    + [
                        "class Worker:",
                        "    def process(self, x: int) -> int:",
                        "        return x * 2",
                        "def main() -> None:",
                        "    pass",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            p_outline = subprocess.run(
                [sys.executable, "-m", "frostbyte", "read", str(py_file), "--outline"],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_outline.returncode, 0, p_outline.stderr)
            self.assertIn("[frostbyte outline:", p_outline.stdout)
            self.assertIn("method|Worker.process|", p_outline.stdout)

            p_sym = subprocess.run(
                [sys.executable, "-m", "frostbyte", "read", str(py_file), "--symbol", "Worker.process"],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_sym.returncode, 0, p_sym.stderr)
            self.assertIn("cache=hit", p_sym.stdout)
            self.assertIn("return x * 2", p_sym.stdout)
            self.assertNotIn("CONST_0", p_sym.stdout)

    def test_signatures_refs_edit_and_map_cli_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = self._env(tmp_path / "data")
            ws = tmp_path / "ws"
            ws.mkdir()
            app_py = ws / "app.py"
            app_py.write_text(
                "class Engine:\n    def run(self, n: int) -> int:\n        return n + 1\n\nres = Engine().run(5)\n",
                encoding="utf-8",
            )

            p_sig = subprocess.run(
                [sys.executable, "-m", "frostbyte", "read", str(app_py), "--symbol", "Engine", "--signatures-only"],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_sig.returncode, 0, p_sig.stderr)
            self.assertIn("[frostbyte signatures: Engine", p_sig.stdout)
            self.assertNotIn("return n + 1", p_sig.stdout)

            p_refs = subprocess.run(
                [sys.executable, "-m", "frostbyte", "refs", "run", str(ws)],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_refs.returncode, 0, p_refs.stderr)
            self.assertIn("[def] app.py:2|", p_refs.stdout)
            self.assertIn("[ref] app.py:5|", p_refs.stdout)

            p_edit = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "frostbyte",
                    "edit",
                    str(app_py),
                    "--symbol",
                    "Engine.run",
                    "--target",
                    "return n + 1",
                    "--replacement",
                    "return n + 2",
                ],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_edit.returncode, 0, p_edit.stderr)
            self.assertIn("[frostbyte edit: app.py::Engine.run", p_edit.stdout)
            self.assertIn("return n + 2", app_py.read_text(encoding="utf-8"))

            p_map = subprocess.run(
                [sys.executable, "-m", "frostbyte", "map", str(ws)],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_map.returncode, 0, p_map.stderr)
            self.assertIn("app.py (5L): Engine(1m)", p_map.stdout)

            p_chk = subprocess.run(
                [sys.executable, "-m", "frostbyte", "map", str(ws), "--check"],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_chk.returncode, 0, p_chk.stderr)
            self.assertIn("[frostbyte map: fresh", p_chk.stdout)

    def test_bypass_and_exec_preserve_paths_with_spaces_and_archive_large_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = self._env(tmp_path / "data")
            env["FROSTBYTE_MAX_BYTES"] = "1200"
            spaced_dir = tmp_path / "dir with spaces"
            spaced_dir.mkdir()
            script_ok = spaced_dir / "echo_ok.py"
            script_ok.write_text('print("OK_WITH_SPACES")\n', encoding="utf-8")

            p_byp = subprocess.run(
                [sys.executable, "-m", "frostbyte", "bypass", "--", sys.executable, str(script_ok)],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_byp.returncode, 0, p_byp.stderr)
            self.assertEqual(p_byp.stdout.strip(), "OK_WITH_SPACES")

            script_big = spaced_dir / "big_out.py"
            script_big.write_text(
                'for i in range(250):\n    print(f"build step {i}: " + "z" * 45)\n',
                encoding="utf-8",
            )
            p_exec = subprocess.run(
                [sys.executable, "-m", "frostbyte", "exec", "--", sys.executable, str(script_big)],
                capture_output=True,
                text=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_exec.returncode, 0, p_exec.stderr)
            self.assertIn("[frostbyte: condensed", p_exec.stdout)
            self.assertIn("archived in ContextStore source_id=", p_exec.stdout)
            self.assertTrue((tmp_path / "data" / "context.db").is_file())


if __name__ == "__main__":
    unittest.main()
