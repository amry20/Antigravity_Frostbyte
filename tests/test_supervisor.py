"""Tests for single-window supervisor and Windows Job Object cleanup."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest

from frostbyte.cli import _build_parser
from frostbyte.supervisor import (
    assign_process_to_job,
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


if __name__ == "__main__":
    unittest.main()
