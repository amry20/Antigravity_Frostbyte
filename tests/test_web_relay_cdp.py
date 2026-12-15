"""Tests for Chrome/Edge CDP WebSocket cookie extraction & browser login flow."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import web_relay_cdp, web_relay_store

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_read_masked_frame(conn: socket.socket) -> tuple[int, bytes]:
    hdr = conn.recv(2)
    while len(hdr) < 2:
        hdr += conn.recv(2 - len(hdr))
    opcode = hdr[0] & 0x0F
    masked = bool(hdr[1] & 0x80)
    length = hdr[1] & 0x7F
    if length == 126:
        ext = conn.recv(2)
        while len(ext) < 2:
            ext += conn.recv(2 - len(ext))
        (length,) = struct.unpack("!H", ext)
    elif length == 127:
        ext = conn.recv(8)
        while len(ext) < 8:
            ext += conn.recv(8 - len(ext))
        (length,) = struct.unpack("!Q", ext)
    mask = conn.recv(4) if masked else b""
    while masked and len(mask) < 4:
        mask += conn.recv(4 - len(mask))
    payload = bytearray()
    while len(payload) < length:
        chunk = conn.recv(length - len(payload))
        if not chunk:
            break
        payload.extend(chunk)
    if masked:
        return opcode, bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return opcode, bytes(payload)


def _ws_send_unmasked_frame(conn: socket.socket, opcode: int, payload: bytes, *, fin: bool = True) -> None:
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    header = bytearray([b0])
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    conn.sendall(bytes(header) + payload)


class _MockCdpServer:
    """Minimal loopback HTTP + RFC 6455 WebSocket mock server for CDP tests."""

    def __init__(self, targets: list[dict[str, object]], cookies: list[dict[str, object]]) -> None:
        self.targets = targets
        self.cookies = cookies
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = int(self._sock.getsockname()[1])
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(3.0)
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw += chunk
            head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
            lines = head.split("\r\n")
            req_line = lines[0]
            path = req_line.split(" ")[1]
            hdrs = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()

            if path == "/json/list":
                body = json.dumps(self.targets).encode("utf-8")
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )
                return
            if path == "/json/version":
                body = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/browser/1"}).encode("utf-8")
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )
                return
            if hdrs.get("upgrade", "").lower() == "websocket":
                key = hdrs.get("sec-websocket-key", "")
                accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                opcode, payload = _ws_read_masked_frame(conn)
                if opcode != 0x1:
                    return
                msg = json.loads(payload.decode("utf-8"))
                # Send a Ping first, then a non-matching CDP event, then fragmented response
                _ws_send_unmasked_frame(conn, 0x9, b"hb")
                pong_op, _ = _ws_read_masked_frame(conn)
                if pong_op != 0xA:
                    return
                _ws_send_unmasked_frame(conn, 0x1, json.dumps({"method": "Network.loadingFinished"}).encode("utf-8"))
                resp_json = json.dumps({"id": msg["id"], "result": {"cookies": self.cookies}}).encode("utf-8")
                mid = len(resp_json) // 2
                _ws_send_unmasked_frame(conn, 0x1, resp_json[:mid], fin=False)
                _ws_send_unmasked_frame(conn, 0x0, resp_json[mid:], fin=True)


class TestWebRelayCdp(unittest.TestCase):
    def test_build_cookie_header_filters_domains_priority_and_expiry(self) -> None:
        now = 1_700_000_000.0
        cookies = [
            {"name": "OTHER", "value": "bad", "domain": "example.com", "expires": now + 1000},
            {"name": "EXPIRED", "value": "old", "domain": ".google.com", "expires": now - 10},
            {"name": "__Secure-1PSID", "value": "psid-root", "domain": ".google.com", "expires": now + 3600},
            {"name": "__Secure-1PSID", "value": "psid-gemini", "domain": "gemini.google.com", "expires": now + 3600},
            {"name": "SID", "value": "sid-val", "domain": ".google.com", "expires": -1},
            {"name": "BADVAL", "value": "a;b", "domain": ".google.com", "expires": now + 100},
        ]
        hdr = web_relay_cdp.build_cookie_header_from_cdp(cookies, now=now)
        self.assertIn("__Secure-1PSID=psid-gemini", hdr)
        self.assertIn("SID=sid-val", hdr)
        self.assertNotIn("OTHER=", hdr)
        self.assertNotIn("EXPIRED=", hdr)
        self.assertNotIn("BADVAL=", hdr)

    def test_cdp_call_rejects_non_loopback_ws(self) -> None:
        with self.assertRaises(ValueError):
            web_relay_cdp.cdp_call("ws://192.168.1.50:9222/devtools/page/1", "Network.getAllCookies")

    def test_inspect_cdp_port_extracts_cookies_via_websocket(self) -> None:
        srv = _MockCdpServer(
            targets=[
                {
                    "type": "page",
                    "url": "https://gemini.google.com/app",
                    "webSocketDebuggerUrl": "",
                }
            ],
            cookies=[
                {"name": "__Secure-1PSID", "value": "abc123", "domain": ".google.com", "expires": -1},
                {"name": "__Secure-1PSIDTS", "value": "ts456", "domain": ".google.com", "expires": -1},
                {"name": "SID", "value": "sid789", "domain": ".google.com", "expires": -1},
            ],
        )
        srv.targets[0]["webSocketDebuggerUrl"] = f"ws://127.0.0.1:{srv.port}/devtools/page/1"
        srv.start()
        try:
            urls, cookie_hdr = web_relay_cdp.inspect_cdp_port(srv.port)
            self.assertEqual(urls, ["https://gemini.google.com/app"])
            self.assertIn("__Secure-1PSID=abc123", cookie_hdr)
            self.assertIn("__Secure-1PSIDTS=ts456", cookie_hdr)
            self.assertIn("SID=sid789", cookie_hdr)
        finally:
            srv.close()

    def test_browser_login_manager_waits_for_gemini_host_and_saves_cookie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            base = Path(tmp_str) / "web_relay"
            fake_exe = Path(tmp_str) / "chrome.exe"
            fake_exe.write_text("", encoding="utf-8")

            class _FakeProc:
                def __init__(self) -> None:
                    self.terminated = False

                def poll(self):
                    return 0 if self.terminated else None

                def terminate(self) -> None:
                    self.terminated = True

                def wait(self, timeout: float = 0.0) -> int:
                    return 0

                def kill(self) -> None:
                    self.terminated = True

            fake_proc = _FakeProc()
            inspect_seq = iter([
                # First poll: still on accounts.google.com with continue=gemini.google.com -> MUST NOT trigger early!
                (["https://accounts.google.com/v3/signin?continue=https%3A%2F%2Fgemini.google.com%2Fapp"], "__Secure-1PSID=p1; SID=s1"),
                # Second poll: redirected onto gemini.google.com -> triggers sync_session & saves!
                (["https://gemini.google.com/app"], "__Secure-1PSID=p1; __Secure-1PSIDTS=ts1; SID=s1"),
            ])

            def _fake_inspect(port: int, timeout: float = 3.0):
                try:
                    return next(inspect_seq)
                except StopIteration:
                    return (["https://gemini.google.com/app"], "__Secure-1PSID=p1; __Secure-1PSIDTS=ts1; SID=s1")

            sync_calls: list[str] = []

            def _fake_sync(cookie_str: str, authuser: str = "0", base_dir=None):
                sync_calls.append(cookie_str)
                return {
                    "logged_in": True,
                    "account_email": "user@example.com",
                    "available_models": [{"id": "3.0-pro", "label": "Pro", "is_default": True}],
                }

            mgr = web_relay_cdp.BrowserLoginManager()
            with (
                patch.object(web_relay_cdp, "find_cdp_browser", return_value=("Google Chrome", fake_exe)),
                patch.object(web_relay_cdp.subprocess, "Popen", return_value=fake_proc),
                patch.object(web_relay_cdp, "inspect_cdp_port", side_effect=_fake_inspect),
                patch.object(web_relay_cdp.web_relay_client, "sync_session", side_effect=_fake_sync),
                patch.object(web_relay_cdp, "_close_cdp_browser", side_effect=lambda p, pr: fake_proc.terminate()),
            ):
                mgr.start(authuser="0", timeout_seconds=15.0, base_dir=base)
                for _ in range(40):
                    st = mgr.status()
                    if not st.get("active"):
                        break
                    time.sleep(0.1)
                st = mgr.status()

            self.assertEqual(st["status"], "logged_in")
            self.assertFalse(st["active"])
            self.assertEqual(st["account_email"], "user@example.com")
            self.assertEqual(len(sync_calls), 1)
            self.assertIn("__Secure-1PSID=p1", web_relay_store.load_cookie(base_dir=base))
            self.assertTrue(fake_proc.terminated)

    def test_cdp_call_enforces_overall_deadline_on_chatty_socket(self) -> None:
        port = web_relay_cdp._allocate_loopback_port()
        stop_ev = threading.Event()

        def _chatty_ws() -> None:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv_sock:
                srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv_sock.bind(("127.0.0.1", port))
                srv_sock.listen(1)
                conn, _ = srv_sock.accept()
                with conn:
                    raw = b""
                    while b"\r\n\r\n" not in raw:
                        chunk = conn.recv(4096)
                        if not chunk:
                            return
                        raw += chunk
                    key = ""
                    for line in raw.decode("latin-1").split("\r\n"):
                        if line.lower().startswith("sec-websocket-key:"):
                            key = line.split(":", 1)[1].strip()
                            break
                    accept = base64.b64encode(
                        hashlib.sha1((key + web_relay_cdp._WS_GUID).encode("ascii")).digest()
                    ).decode("ascii")
                    conn.sendall(
                        (
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                        ).encode("ascii")
                    )
                    # Keep sending unrelated event frames every 60ms without answering id=1
                    while not stop_ev.is_set():
                        try:
                            payload = json.dumps({"method": "Network.loadingFinished", "params": {}}).encode("utf-8")
                            conn.sendall(bytes([0x81, len(payload)]) + payload)
                            time.sleep(0.06)
                        except OSError:
                            break

        t = threading.Thread(target=_chatty_ws, daemon=True)
        t.start()
        started = time.monotonic()
        try:
            with self.assertRaises(TimeoutError):
                web_relay_cdp.cdp_call(
                    f"ws://127.0.0.1:{port}/devtools/page/chatty",
                    "Network.getAllCookies",
                    timeout=0.35,
                )
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.5)
        finally:
            stop_ev.set()
            t.join(timeout=1.0)

    def test_inspect_cdp_port_per_target_cooldown_and_failover(self) -> None:
        web_relay_cdp.reset_cdp_cooldowns()
        ws_bad = "ws://127.0.0.1:9222/devtools/page/bad_tab"
        ws_good = "ws://127.0.0.1:9222/devtools/page/good_tab"
        calls: list[str] = []

        def _fake_http_get(url: str, timeout: float = 3.0):
            if url.endswith("/json/list"):
                return [
                    {"type": "page", "url": "https://gemini.google.com/app", "webSocketDebuggerUrl": ws_bad},
                    {"type": "page", "url": "https://accounts.google.com/", "webSocketDebuggerUrl": ws_good},
                ]
            return {}

        def _fake_cdp_call(ws_url: str, method: str, params=None, *, timeout: float = 5.0):
            calls.append(ws_url)
            if ws_url == ws_bad:
                raise ConnectionError("tab crashed")
            return {
                "cookies": [
                    {"name": "__Secure-1PSID", "value": "ok-psid", "domain": ".google.com", "expires": -1},
                ]
            }

        try:
            with (
                patch.object(web_relay_cdp, "_http_get_json", side_effect=_fake_http_get),
                patch.object(web_relay_cdp, "cdp_call", side_effect=_fake_cdp_call),
            ):
                _urls1, ck1 = web_relay_cdp.inspect_cdp_port(9222, timeout=2.0)
                self.assertIn("__Secure-1PSID=ok-psid", ck1)
                self.assertEqual(calls, [ws_bad, ws_good])
                self.assertGreater(web_relay_cdp._is_target_in_cooldown(ws_bad), 0.0)

                calls.clear()
                _urls2, ck2 = web_relay_cdp.inspect_cdp_port(9222, timeout=2.0)
                self.assertIn("__Secure-1PSID=ok-psid", ck2)
                # Bad tab is skipped while in per-target cooldown; goes straight to healthy tab.
                self.assertEqual(calls, [ws_good])
        finally:
            web_relay_cdp.reset_cdp_cooldowns()


if __name__ == "__main__":
    unittest.main()
