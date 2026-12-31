"""Tests for single-window supervisor and Windows Job Object cleanup."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from frostbyte.cli import _build_parser
from frostbyte.supervisor import (
    apply_mitm_proxy_env,
    assign_process_to_job,
    build_combined_ca_bundle,
    close_job_handle,
    create_kill_on_close_job,
)


class SupervisorTests(unittest.TestCase):
    def test_cli_serve_subcommand_parses(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(
            ["serve", "--port", "8787", "--mitm-port", "8082", "--no-open", "--launch-ide", "--kill-ide-on-exit"]
        )
        self.assertEqual(args.subcommand, "serve")
        self.assertEqual(args.port, 8787)
        self.assertEqual(args.mitm_port, 8082)
        self.assertTrue(args.no_open)
        self.assertTrue(args.launch_ide)
        self.assertTrue(args.kill_ide_on_exit)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object test")
    def test_job_object_kills_child_on_close(self) -> None:
        job = create_kill_on_close_job()
        self.assertIsNotNone(job)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            creationflags=0x08000000,
        )
        try:
            assigned = assign_process_to_job(job, proc)
            self.assertTrue(assigned)
            self.assertIsNone(proc.poll())
            close_job_handle(job)
            job = None
            rc = proc.wait(timeout=3)
            self.assertIsNotNone(rc)
        finally:
            close_job_handle(job)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

    def test_apply_mitm_proxy_env_sets_codex_ca_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp)
            mitm_ca = mitm_dir / "mitmproxy-ca-cert.pem"
            mitm_ca.write_text(
                "-----BEGIN CERTIFICATE-----\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A\n-----END CERTIFICATE-----\n",
                encoding="utf-8",
            )
            env: dict[str, str] = {}
            apply_mitm_proxy_env(env, host="127.0.0.1", mitm_port=8082, mitm_dir=mitm_dir)
            bundle = Path(env["CODEX_CA_CERTIFICATE"])
            self.assertTrue(bundle.is_file())
            self.assertEqual(bundle, mitm_dir / "frostbyte-ca-bundle.pem")
            self.assertEqual(env["SSL_CERT_FILE"], str(bundle))
            self.assertEqual(env["REQUESTS_CA_BUNDLE"], str(bundle))
            self.assertEqual(env["NODE_EXTRA_CA_CERTS"], str(mitm_ca))
            self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:8082")
            self.assertIn("-----BEGIN CERTIFICATE-----", bundle.read_text(encoding="utf-8"))
            self.assertEqual(build_combined_ca_bundle(mitm_dir), bundle)

    def test_probe_frostbyte_ui_distinguishes_frostbyte_vs_foreign_service(self) -> None:
        import io
        from unittest.mock import patch
        from frostbyte.supervisor import _probe_frostbyte_ui

        class _FakeResp:
            def __init__(self, status: int, body: bytes) -> None:
                self.status = status
                self._buf = io.BytesIO(body)

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

        with patch("urllib.request.urlopen", return_value=_FakeResp(200, b'{"runtime":{"mitm_port":8082}}')):
            self.assertTrue(_probe_frostbyte_ui("127.0.0.1", 8787))

        with patch("urllib.request.urlopen", return_value=_FakeResp(200, b'{"service":"hermes_gateway"}')):
            self.assertFalse(_probe_frostbyte_ui("127.0.0.1", 8787))

    def test_run_supervisor_restarts_dead_wake_thread_with_cap(self) -> None:
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from frostbyte.config import Config
        from frostbyte.supervisor import run_supervisor
        from frostbyte import cie_wake

        starts = 0
        stop_ref = []

        def _dying_loop(stop_event, _base_dir=None):
            nonlocal starts
            starts += 1
            stop_ref.append(stop_event)

        buf = io.StringIO()
        with (
            patch("frostbyte.supervisor.create_kill_on_close_job", return_value=None),
            patch("frostbyte.supervisor._is_port_open", return_value=True),
            patch("frostbyte.supervisor._probe_frostbyte_ui", return_value=True),
            patch("frostbyte.supervisor.signal.signal"),
            patch("frostbyte.byom.config.load_byom_config", side_effect=RuntimeError("skip byom")),
            patch.object(cie_wake, "wake_enabled", return_value=True),
            patch.object(cie_wake, "wake_watch_loop", side_effect=_dying_loop),
            redirect_stdout(buf),
        ):
            import threading

            orig_wait = threading.Event.wait
            ticks = 0

            def _fast_wait(self_ev, timeout=None):
                nonlocal ticks
                ticks += 1
                if "reached restart cap; running degraded" in buf.getvalue() or ticks > 40:
                    self_ev.set()
                    return True
                return orig_wait(self_ev, min(timeout, 0.01) if timeout is not None else None)

            with patch.object(threading.Event, "wait", _fast_wait), tempfile.TemporaryDirectory() as tmp:
                rc = run_supervisor(Config(data_dir=Path(tmp)), open_browser=False, launch_ide=False)
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertEqual(starts, 4)  # 1 initial start + 3 bounded restarts
        self.assertIn("restarting (1/3)", out)
        self.assertIn("restarting (3/3)", out)
        self.assertIn("reached restart cap; running degraded", out)

if __name__ == "__main__":
    unittest.main()
