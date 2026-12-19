"""Regression tests: Stage-2 post-fix review must outrank advisory mid-checks.

Covers the observed live failure (uji 8): a mid_task_check relay job held the
persistent relay turn lock while the post_fix_review task waited only the
hard-capped 25s and failed with `relay_lock_busy:...waited_25s (Permission
denied)` twice — so Main's work went un-reviewed. Fix: review-purpose turns
wait up to 75s for the lock and retry once; mid-checks skip (not queue) while a
review job is running on the same session.
"""

from __future__ import annotations

import contextlib
import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from frostbyte import smart_router, web_relay_client
from frostbyte.config import Config
from frostbyte.dashboard import make_handler


def _completed_stream(text: str = "LGTM: ship it") -> dict:
    return {
        "status": "completed",
        "summary": {"text": text, "display_text": text, "conversationId": "c1", "requestId": "r1", "responseId": "p1"},
        "stderr": "",
        "http_status": "200",
        "elapsed": 0.1,
        "meta": {},
        "timed_out": False,
        "cancelled": False,
    }


class StreamLockPriorityTests(unittest.TestCase):
    def test_review_purpose_retries_lock_once_and_succeeds(self) -> None:
        calls: list[float] = []

        def _lock(_relay_id, _base, *, timeout_sec):  # noqa: ANN001
            calls.append(timeout_sec)
            if len(calls) == 1:
                raise TimeoutError("Timed out waiting for file lock: [Errno 13] Permission denied")
            return contextlib.nullcontext()

        with (
            patch.object(web_relay_client, "_get_relay_lock", side_effect=_lock),
            patch.object(web_relay_client, "_stream_gemini_turn_unlocked", return_value=_completed_stream()),
            patch.object(web_relay_client.time, "sleep") as sleep,
        ):
            res = web_relay_client.stream_gemini_turn(
                prompt="review this",
                relay_id="ws_test",
                timeout=110,
                purpose="post_fix_review",
            )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(len(calls), 2, "review must retry the turn lock once")
        sleep.assert_called_once()

    def test_default_purpose_does_not_retry(self) -> None:
        # Advisory purposes (mid_task_check) must SKIP gracefully on lock-busy,
        # not raise relay_lock_busy (which polluted the failure count + breaker).
        lock = patch.object(
            web_relay_client,
            "_get_relay_lock",
            side_effect=TimeoutError("Timed out waiting for file lock: [Errno 13] Permission denied"),
        )
        stream = patch.object(web_relay_client, "_stream_gemini_turn_unlocked", return_value=_completed_stream())
        with lock as lg, stream:
            res = web_relay_client.stream_gemini_turn(prompt="check", relay_id="ws_test", timeout=45, purpose="mid_task_check")
        self.assertEqual(res["status"], "skipped")
        self.assertIn("relay_lock_busy:ws_test", res["stderr"])
        self.assertEqual(lg.call_count, 1)

    def test_stream_timeout_is_not_retried_but_keeps_busy_wrapper(self) -> None:
        def _stream(**_kwargs):  # noqa: ANN003
            raise TimeoutError("connection timed out mid-turn")

        with (
            patch.object(web_relay_client, "_get_relay_lock", return_value=contextlib.nullcontext()) as lg,
            patch.object(web_relay_client, "_stream_gemini_turn_unlocked", side_effect=_stream),
        ):
            with self.assertRaises(TimeoutError) as ctx:
                web_relay_client.stream_gemini_turn(prompt="review", relay_id="ws_test", timeout=110, purpose="post_fix_review")
        self.assertIn("relay_lock_busy:ws_test", str(ctx.exception))
        self.assertEqual(lg.call_count, 1, "no lock retry once the turn itself started")

    def test_review_waits_longer_for_lock_than_default(self) -> None:
        waits: list[float] = []

        def _lock(_relay_id, _base, *, timeout_sec):  # noqa: ANN001
            waits.append(timeout_sec)
            return contextlib.nullcontext()

        with (
            patch.object(web_relay_client, "_get_relay_lock", side_effect=_lock),
            patch.object(web_relay_client, "_stream_gemini_turn_unlocked", return_value=_completed_stream()),
        ):
            web_relay_client.stream_gemini_turn(prompt="review", relay_id="ws_test", timeout=110, purpose="post_fix_review")
            web_relay_client.stream_gemini_turn(prompt="check", relay_id="ws_test", timeout=110, purpose="mid_task_check")
        self.assertGreater(waits[0], 25.0, "review lock wait must exceed the old 25s cap")
        self.assertAlmostEqual(waits[1], 25.0, places=3)


class BackgroundTurnPurposeTests(unittest.TestCase):
    def test_start_background_turn_persists_purpose_and_reaches_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            captured: dict = {}

            class _FakeThread:
                def __init__(self, *, target=None, kwargs=None, name="", daemon=None):  # noqa: ANN001, ANN002, ANN003
                    captured["kwargs"] = dict(kwargs or {})

                def start(self) -> None:
                    pass

            with patch.object(web_relay_client.threading, "Thread", _FakeThread):
                task = web_relay_client.start_background_turn(
                    prompt="review",
                    relay_id="ws_test",
                    base_dir=Path(td),
                    purpose="post_fix_review",
                )
            self.assertEqual(task.get("purpose"), "post_fix_review")
            self.assertEqual(captured["kwargs"].get("purpose"), "post_fix_review")
            self.assertEqual(captured["kwargs"].get("task_id"), task["task_id"])

    def test_auth_unhealthy_does_not_raise_name_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with patch.object(
                web_relay_client.web_relay_store,
                "is_account_auth_healthy",
                return_value=False,
            ):
                res = web_relay_client.start_background_turn(
                    prompt="review",
                    relay_id="ws_test",
                    base_dir=Path(td),
                    purpose="post_fix_review",
                )
                worker_res = web_relay_client._execute_task_worker(
                    "task_auth_bad",
                    prompt="review",
                    model="fast",
                    mode_id=None,
                    effort="low",
                    conversation_id="",
                    parent_request_id="",
                    parent_response_id="",
                    relay_id="ws_test",
                    dm=False,
                    timeout=30,
                    base_dir=Path(td),
                )
            for out in (res, worker_res):
                self.assertFalse(out["ok"])
                self.assertEqual(out["http_status"], "401")
                self.assertIsInstance(out["elapsed"], float)
                self.assertTrue(out["meta"]["auth_gated"])


class MidCheckYieldTests(unittest.TestCase):
    def test_is_post_fix_review_running_variants(self) -> None:
        self.assertTrue(
            smart_router.is_post_fix_review_running(
                {"pending_web_task": {"purpose": "post_fix_review", "status": "running"}}
            )
        )
        self.assertFalse(
            smart_router.is_post_fix_review_running(
                {"pending_web_task": {"purpose": "mid_task_check", "status": "running"}}
            )
        )
        self.assertFalse(
            smart_router.is_post_fix_review_running(
                {"pending_web_task": {"purpose": "post_fix_review", "status": "completed"}}
            )
        )
        self.assertFalse(smart_router.is_post_fix_review_running({"pending_web_task": None}))
        self.assertFalse(smart_router.is_post_fix_review_running(None))

    def test_run_collab_job_forwards_purpose_to_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job = {
                "session_key": "rlp-1",
                "purpose": "post_fix_review",
                "prompt": "review the diff",
                "model": "fast",
                "relay_id": "ws_test",
                "collab_dir": str(Path(td) / "collab"),
                "relay_dir": str(Path(td) / "relay"),
                "cwd": td,
            }
            done = {
                "status": "completed",
                "display_text": "LGTM: ship it",
                "conversation_id": "c1",
                "request_id": "r1",
                "response_id": "p1",
                "collab_managed": True,
            }
            with (
                patch.object(smart_router.web_relay_client, "start_background_turn", return_value={"task_id": "task_000011112222"}) as sbt,
                patch.object(smart_router, "_wait_until_terminal", return_value=done),
            ):
                smart_router.run_collab_job(job)
            self.assertEqual(sbt.call_args.kwargs.get("purpose"), "post_fix_review")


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

    def test_review_dispatch_creates_task_with_purpose(self) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/collab/dispatch",
            data=json.dumps(
                {
                    "session_key": "dash-rlp-1",
                    "purpose": "post_fix_review",
                    "prompt": "review this diff",
                    "model": "fast",
                    "relay_id": "ws_dash",
                    "diff_hash": "abc123",
                    "collab_dir": str(self.tp / "collab"),
                    "relay_dir": str(self.tp / "web_relay"),
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with (
            patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_000033334444"}) as sbt,
            patch.object(smart_router, "trigger_collab_job_thread"),
            urllib.request.urlopen(req, timeout=5) as resp,
        ):
            body = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(body["ok"])
        sbt.assert_called_once()
        self.assertEqual(sbt.call_args.kwargs.get("purpose"), "post_fix_review")


if __name__ == "__main__":
    unittest.main()
