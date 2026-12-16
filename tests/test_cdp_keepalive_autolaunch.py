"""Regression: the CDP keepalive must guarantee a LIVE CDP browser, not just a
valid cookie (u12 incident: cookie fresh, relay browser dead, every turn failed)."""

from __future__ import annotations

import threading
import unittest
from pathlib import Path

from frostbyte import web_relay_cdp


class KeepaliveBrowserGuaranteeTests(unittest.TestCase):
    def _run_once(self, *, logged_in: bool, reachable: bool, auto_cdp: bool = True):
        orig_ensure = web_relay_cdp.ensure_web_relay_session
        orig_probe = web_relay_cdp.probe_cdp_endpoint
        orig_start = web_relay_cdp.start_browser_login
        launches: list[dict] = []
        logs: list[str] = []
        try:
            web_relay_cdp.ensure_web_relay_session = lambda **kw: {
                "logged_in": logged_in,
                "method": "sync_session",
                "account_email": "x@y.z" if logged_in else "",
            }
            web_relay_cdp.probe_cdp_endpoint = lambda *a, **k: {"reachable": reachable}

            def fake_start(**kw):
                launches.append(kw)
                return {"status": "started"}

            web_relay_cdp.start_browser_login = fake_start
            stop = threading.Event()
            th = web_relay_cdp.start_web_relay_keepalive_thread(
                stop_event=stop,
                auto_cdp_login=auto_cdp,
                interval_minutes=0.0,
                startup_delay_sec=0.0,
                on_log=logs.append,
            )
            th.join(timeout=5.0)
        finally:
            web_relay_cdp.ensure_web_relay_session = orig_ensure
            web_relay_cdp.probe_cdp_endpoint = orig_probe
            web_relay_cdp.start_browser_login = orig_start
        return launches, logs

    def test_valid_cookie_but_dead_cdp_triggers_browser_login_path(self) -> None:
        launches, logs = self._run_once(logged_in=True, reachable=False)
        self.assertEqual(len(launches), 1)
        self.assertTrue(launches[0].get("if_idle"))
        self.assertTrue(any("CDP port dark" in m for m in logs))
        self.assertTrue(any("browser-login path" in m for m in logs))

    def test_live_cdp_does_not_relaunch(self) -> None:
        launches, logs = self._run_once(logged_in=True, reachable=True)
        self.assertEqual(launches, [])
        self.assertFalse(any("CDP port dark" in m for m in logs))

    def test_logged_out_path_does_not_probe(self) -> None:
        launches, _logs = self._run_once(logged_in=False, reachable=False)
        self.assertEqual(launches, [])

    def test_auto_cdp_disabled_skips_launch(self) -> None:
        launches, _logs = self._run_once(logged_in=True, reachable=False, auto_cdp=False)
        self.assertEqual(launches, [])


if __name__ == "__main__":
    unittest.main()
