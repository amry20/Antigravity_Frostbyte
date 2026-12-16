"""Regression: the CDP keepalive must NOT relaunch the browser merely because
the CDP port is closed (the login flow closes it by design and the relay
transport is pure HTTP). It refreshes only when the stored cookie is stale."""

from __future__ import annotations

import os
import threading
import time
import unittest
from pathlib import Path

from frostbyte import web_relay_cdp


class KeepaliveCookieAgeTests(unittest.TestCase):
    def _run_once(self, *, cookie_age_sec: float, logged_in: bool = True):
        orig_ensure = web_relay_cdp.ensure_web_relay_session
        orig_start = web_relay_cdp.start_browser_login
        from frostbyte import web_relay_store

        orig_ck = web_relay_store.cookie_file_path
        launches: list[dict] = []
        logs: list[str] = []
        with __import__("tempfile").TemporaryDirectory() as td:
            base = Path(td)
            ck = base / "cookie.txt"
            ck.write_text("x", encoding="utf-8")
            os.utime(ck, (time.time() - cookie_age_sec, time.time() - cookie_age_sec))
            try:
                web_relay_cdp.ensure_web_relay_session = lambda **kw: {
                    "logged_in": logged_in,
                    "method": "sync_session",
                    "account_email": "x@y.z" if logged_in else "",
                }

                def fake_start(**k):
                    launches.append(k)
                    return {"status": "started"}

                web_relay_cdp.start_browser_login = fake_start
                web_relay_store.cookie_file_path = lambda bd=None: ck
                stop = threading.Event()
                th = web_relay_cdp.start_web_relay_keepalive_thread(
                    stop_event=stop,
                    base_dir=base,
                    auto_cdp_login=True,
                    interval_minutes=0.0,
                    startup_delay_sec=0.0,
                    on_log=logs.append,
                )
                th.join(timeout=5.0)
            finally:
                web_relay_cdp.ensure_web_relay_session = orig_ensure
                web_relay_cdp.start_browser_login = orig_start
                web_relay_store.cookie_file_path = orig_ck
        return launches, logs

    def test_fresh_cookie_does_not_launch_browser(self) -> None:
        launches, logs = self._run_once(cookie_age_sec=60)
        self.assertEqual(launches, [])
        self.assertFalse(any("stale" in m for m in logs))

    def test_stale_cookie_triggers_refresh(self) -> None:
        launches, logs = self._run_once(cookie_age_sec=3600)
        self.assertEqual(len(launches), 1)
        self.assertTrue(launches[0].get("if_idle"))
        self.assertTrue(any("stale" in m for m in logs))

    def test_logged_out_never_launches_from_this_branch(self) -> None:
        launches, _ = self._run_once(cookie_age_sec=3600, logged_in=False)
        self.assertEqual(launches, [])  # ensure_web_relay_session itself owns that path


if __name__ == "__main__":
    unittest.main()
