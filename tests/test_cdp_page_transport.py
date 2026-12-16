"""Regression for the browser-context relay transport (u22 root fix):
page_fetch expression/parsing, gemini page discovery, ensure_gemini_page target
creation, CDP transport selection + HTTP fallback in the client."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from frostbyte import web_relay_cdp as cdp
from frostbyte import web_relay_client as wrc


class FindPageTests(unittest.TestCase):
    TARGETS = [
        {"type": "page", "url": "https://example.com", "webSocketDebuggerUrl": "ws://127.0.0.1:9/w1"},
        {
            "type": "page",
            "url": "https://gemini.google.com/app",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9/w2",
        },
        {"type": "iframe", "url": "https://gemini.google.com/x", "webSocketDebuggerUrl": "ws://127.0.0.1:9/w3"},
    ]

    def test_finds_gemini_page(self) -> None:
        with patch.object(cdp, "_http_get_json", return_value=self.TARGETS):
            self.assertEqual(cdp.find_gemini_page(9), "ws://127.0.0.1:9/w2")

    def test_no_gemini_page_empty(self) -> None:
        with patch.object(cdp, "_http_get_json", return_value=[{"type": "page", "url": "https://other"}]):
            self.assertEqual(cdp.find_gemini_page(9), "")

    def test_ensure_creates_target(self) -> None:
        seen = {"created": False}

        def fake_get(url, timeout=None):
            if "/json/version" in url:
                return {"webSocketDebuggerUrl": "ws://127.0.0.1:9/browser"}
            if seen["created"]:
                return FindPageTests.TARGETS
            return [FindPageTests.TARGETS[0]]

        def fake_call(ws, method, params=None, timeout=None):
            if method == "Target.createTarget":
                seen["created"] = True
            return {"result": {}}

        with patch.object(cdp, "_http_get_json", fake_get), patch.object(cdp, "cdp_call", fake_call):
            ws = cdp.ensure_gemini_page(9, settle_sec=2.0)
        self.assertEqual(ws, "ws://127.0.0.1:9/w2")
        self.assertTrue(seen["created"])


class PageFetchTests(unittest.TestCase):
    def test_expression_and_parse(self) -> None:
        captured = {}

        def fake_call(ws_url, method, params=None, *, timeout=5.0):
            captured["method"] = method
            captured["expr"] = (params or {}).get("expression", "")
            payload = json.dumps({"status": 200, "body": "RESP"})
            # cdp_call returns msg["result"] -> for Runtime.evaluate that is
            # {"result": {"type": "string", "value": ...}}
            return {"result": {"type": "string", "value": payload}}

        with patch.object(cdp, "cdp_call", fake_call):
            out = cdp.page_fetch("ws://127.0.0.1:9/w", "https://x/y", {"A": "b"}, "f.req=1", timeout=30)
        self.assertEqual(out, (200, "RESP"))
        self.assertEqual(captured["method"], "Runtime.evaluate")
        self.assertIn("credentials:'include'", captured["expr"])
        self.assertIn("https://x/y", captured["expr"])
        self.assertIn("f.req=1", captured["expr"])

    def test_bad_value_returns_none(self) -> None:
        with patch.object(cdp, "cdp_call", return_value={"result": {"type": "string", "value": "nope"}}):
            self.assertIsNone(cdp.page_fetch("ws://127.0.0.1:9/w", "u", {}, "b"))


class ClientTransportTests(unittest.TestCase):
    def test_mode_http_skips_cdp(self) -> None:
        with patch.dict("os.environ", {"FROSTBYTE_RELAY_TRANSPORT": "http", "PYTEST_CURRENT_TEST": ""}):
            self.assertIsNone(
                wrc._try_cdp_page_transport(url="u", headers=[], body="b", timeout=10, on_frame=None, cancel_event=None)
            )

    def test_auto_without_live_port_falls_back(self) -> None:
        with patch.dict("os.environ", {"FROSTBYTE_RELAY_TRANSPORT": "auto", "PYTEST_CURRENT_TEST": ""}), patch.object(
            cdp, "get_active_cdp_port", return_value=0
        ):
            self.assertIsNone(
                wrc._try_cdp_page_transport(url="u", headers=[], body="b", timeout=10, on_frame=None, cancel_event=None)
            )

    def test_cdp_success_returns_contract_tuple(self) -> None:
        body = ")]}'\n" + json.dumps([[["PONG"]]])
        with patch.dict("os.environ", {"FROSTBYTE_RELAY_TRANSPORT": "auto", "PYTEST_CURRENT_TEST": ""}), patch.object(
            cdp, "get_active_cdp_port", return_value=1234
        ), patch.object(cdp, "ensure_gemini_page", return_value="ws://127.0.0.1:1234/p"), patch.object(
            cdp, "page_fetch", return_value=(200, body)
        ):
            out = wrc._try_cdp_page_transport(
                url="u", headers=["Content-Type: application/x-www-form-urlencoded", "Cookie: a=b"],
                body="f.req=x", timeout=10, on_frame=None, cancel_event=None,
            )
        self.assertIsNotNone(out)
        status, text, items, timed_out, err, cancelled = out
        self.assertEqual(status, "200")
        self.assertEqual(text, body)
        self.assertFalse(timed_out)
        self.assertFalse(cancelled)

    def test_pytest_guard_default(self) -> None:
        # inside pytest without explicit cdp mode -> never touch CDP
        with patch.dict("os.environ", {"FROSTBYTE_RELAY_TRANSPORT": "auto", "PYTEST_CURRENT_TEST": "x::y"}):
            self.assertIsNone(
                wrc._try_cdp_page_transport(url="u", headers=[], body="b", timeout=5, on_frame=None, cancel_event=None)
            )


if __name__ == "__main__":
    unittest.main()
