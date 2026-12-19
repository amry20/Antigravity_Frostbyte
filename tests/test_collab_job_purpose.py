"""Regression tests: Stage-2 post-fix review must outrank advisory mid-checks.

Salvaged from the removed relay lock-priority suite: the transport lock is
gone, but the purpose plumbing is not - a running post_fix_review collab job
still makes advisory mid_task_checks yield, run_collab_job still forwards the
purpose to the native reviewer turn, and the dashboard dispatch still carries
the purpose into the collab job it schedules.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from frostbyte import smart_router
from frostbyte.config import Config
from frostbyte.dashboard import make_handler


class MidCheckYieldTests(unittest.TestCase):
    def test_is_post_fix_review_running_variants(self) -> None:
        self.assertTrue(
            smart_router.is_post_fix_review_running(
                {"pending_collab_job": {"purpose": "post_fix_review", "status": "running"}}
            )
        )
        self.assertFalse(
            smart_router.is_post_fix_review_running(
                {"pending_collab_job": {"purpose": "mid_task_check", "status": "running"}}
            )
        )
        self.assertFalse(
            smart_router.is_post_fix_review_running(
                {"pending_collab_job": {"purpose": "post_fix_review", "status": "completed"}}
            )
        )
        self.assertFalse(smart_router.is_post_fix_review_running({"pending_collab_job": None}))
        self.assertFalse(smart_router.is_post_fix_review_running(None))

    def test_run_collab_job_forwards_purpose_to_native_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job = {
                "session_key": "cjp-1",
                "purpose": "post_fix_review",
                "prompt": "review the diff",
                "collab_dir": str(Path(td) / "collab"),
                "cwd": td,
            }
            with patch.object(
                smart_router,
                "_call_native_reviewer",
                return_value=("LGTM: ship it", "gemini-3-flash", ""),
            ) as call:
                out = smart_router.run_collab_job(job)
            self.assertTrue(out.get("ok"), out)
            self.assertEqual(out.get("purpose"), "post_fix_review")
            call.assert_called_once()
            self.assertIn("review the diff", call.call_args.args[0])


class DashboardDispatchPurposeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tp = Path(self._tmp.name)
        self.mitm_dir = self.tp / "mitm"
        self.mitm_dir.mkdir()
        (self.mitm_dir / "events.jsonl").write_text("", encoding="utf-8")
        (self.mitm_dir / "usage.jsonl").write_text("", encoding="utf-8")
        self.cfg = Config(data_dir=self.tp)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.cfg, mitm_dir=self.mitm_dir))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def test_review_dispatch_schedules_job_with_purpose(self) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/collab/dispatch",
            data=json.dumps(
                {
                    "session_key": "dash-cjp-1",
                    "purpose": "post_fix_review",
                    "prompt": "review this diff",
                    "diff_hash": "abc123",
                    "collab_dir": str(self.tp / "collab"),
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with (
            patch.object(smart_router, "trigger_collab_job_thread") as trigger,
            urllib.request.urlopen(req, timeout=5) as resp,
        ):
            body = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(body["ok"])
        trigger.assert_called_once()
        scheduled = trigger.call_args.args[0]
        self.assertEqual(scheduled.get("purpose"), "post_fix_review")
        self.assertEqual(scheduled.get("session_key"), "dash-cjp-1")


if __name__ == "__main__":
    unittest.main()
