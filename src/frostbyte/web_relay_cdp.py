"""Browser CDP login & cookie extraction helper for FrostByte Gemini Web Relay.

Pure Python 3.11 stdlib (no Playwright/Selenium dependency). Launches a local
Chromium-based browser (Chrome/Edge/Brave) with an isolated FrostByte profile
and loopback CDP port, waits for the user to finish signing into
https://gemini.google.com, extracts the ``.google.com`` / ``gemini.google.com``
session cookies via RFC 6455 WebSocket (``Network.getAllCookies`` /
``Storage.getCookies``), verifies them via ``web_relay_client.sync_session``,
and saves them into ``web_relay_store``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import web_relay_client, web_relay_store

GEMINI_LOGIN_URL = "https://gemini.google.com/app"
DEFAULT_LOGIN_TIMEOUT_S = 180.0
_CDP_HTTP_TIMEOUT_S = 3.0
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_CDP_TARGET_COOLDOWN_BASE_SEC = 3.0
_CDP_TARGET_COOLDOWN_MAX_SEC = 30.0

_CDP_TARGET_GUARD = threading.Lock()
_CDP_TARGET_COOLDOWN: dict[str, dict[str, Any]] = {}


def _normalize_cdp_target_key(ws_url: str) -> str:
    return str(ws_url or "").strip()


def _is_target_in_cooldown(ws_url: str, *, now: float | None = None) -> float:
    key = _normalize_cdp_target_key(ws_url)
    if not key:
        return 0.0
    cur_now = time.monotonic() if now is None else float(now)
    with _CDP_TARGET_GUARD:
        entry = _CDP_TARGET_COOLDOWN.get(key)
        if not entry:
            return 0.0
        rem = float(entry.get("cooldown_until") or 0.0) - cur_now
        return rem if rem > 0.0 else 0.0


def _record_target_outcome(
    ws_url: str,
    *,
    ok: bool,
    error: str = "",
    now: float | None = None,
) -> float:
    key = _normalize_cdp_target_key(ws_url)
    if not key:
        return 0.0
    cur_now = time.monotonic() if now is None else float(now)
    with _CDP_TARGET_GUARD:
        if ok:
            _CDP_TARGET_COOLDOWN.pop(key, None)
            return 0.0
        prev = _CDP_TARGET_COOLDOWN.get(key) or {}
        failures = int(prev.get("failures") or 0) + 1
        delay = min(_CDP_TARGET_COOLDOWN_MAX_SEC, _CDP_TARGET_COOLDOWN_BASE_SEC * (2 ** min(failures - 1, 4)))
        _CDP_TARGET_COOLDOWN[key] = {
            "failures": failures,
            "cooldown_until": cur_now + delay,
            "last_error": str(error or ""),
        }
        return delay


def reset_cdp_cooldowns(ws_url: str | None = None) -> None:
    """Clear per-target CDP cooldown state (all targets if ws_url is None)."""
    with _CDP_TARGET_GUARD:
        if ws_url is None:
            _CDP_TARGET_COOLDOWN.clear()
            return
        _CDP_TARGET_COOLDOWN.pop(_normalize_cdp_target_key(ws_url), None)

_GOOGLE_COOKIE_DOMAINS = (
    "gemini.google.com",
    ".google.com",
    "google.com",
    "accounts.google.com",
    "ogs.google.com",
)


def _domain_priority(domain: str) -> int:
    d = (domain or "").strip().lower()
    if d == "gemini.google.com":
        return 4
    if d in {".google.com", "google.com"}:
        return 3
    if d == "accounts.google.com":
        return 2
    if d.endswith(".google.com"):
        return 1
    return 0


def find_cdp_browser() -> tuple[str, Path] | None:
    """Locate an installed Chromium-based browser executable for CDP login."""
    env_override = (os.environ.get("FROSTBYTE_CDP_BROWSER") or "").strip()
    if env_override:
        p = Path(env_override).expanduser()
        if p.is_file():
            return (p.stem or "Custom Browser", p)

    candidates: list[tuple[str, Path]] = []
    if sys.platform == "win32":
        roots = [
            os.environ.get("PROGRAMFILES", ""),
            os.environ.get("PROGRAMFILES(X86)", ""),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        rel_specs = [
            ("Google Chrome", Path("Google/Chrome/Application/chrome.exe")),
            ("Microsoft Edge", Path("Microsoft/Edge/Application/msedge.exe")),
            ("Brave", Path("BraveSoftware/Brave-Browser/Application/brave.exe")),
            ("Chromium", Path("Chromium/Application/chrome.exe")),
        ]
        for root in roots:
            if not root:
                continue
            rpath = Path(root)
            for label, rel in rel_specs:
                candidates.append((label, rpath / rel))
        which_specs = [
            ("Google Chrome", "chrome"),
            ("Microsoft Edge", "msedge"),
            ("Brave", "brave"),
            ("Chromium", "chromium"),
        ]
    elif sys.platform == "darwin":
        candidates.extend([
            ("Google Chrome", Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")),
            ("Microsoft Edge", Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")),
            ("Brave", Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser")),
            ("Chromium", Path("/Applications/Chromium.app/Contents/MacOS/Chromium")),
        ])
        which_specs = [
            ("Google Chrome", "google-chrome"),
            ("Microsoft Edge", "microsoft-edge"),
            ("Chromium", "chromium"),
        ]
    else:
        which_specs = [
            ("Google Chrome", "google-chrome"),
            ("Google Chrome", "google-chrome-stable"),
            ("Microsoft Edge", "microsoft-edge"),
            ("Chromium", "chromium"),
            ("Chromium", "chromium-browser"),
            ("Brave", "brave-browser"),
        ]

    for label, path in candidates:
        if path.is_file():
            return (label, path)
    for label, bin_name in which_specs:
        found = shutil.which(bin_name)
        if found:
            p = Path(found)
            if p.is_file():
                return (label, p)
    return None


def _cdp_state_file(base_dir: Path | str | None = None) -> Path:
    from . import web_relay_store

    return web_relay_store.resolve_web_relay_dir(base_dir) / "cdp_state.json"


def _write_cdp_state(port: int, account_id: str, base_dir: Path | str | None = None) -> None:
    """Persist the LIVE relay CDP port cross-process (launcher uses an ephemeral
    port; probing a hardcoded 9222 would then always lie)."""
    try:
        p = _cdp_state_file(base_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"port": int(port), "account_id": str(account_id or ""), "updated_at": time.time()}),
            encoding="utf-8",
        )
        tmp.replace(p)
    except OSError:
        pass


def get_active_cdp_port(base_dir: Path | str | None = None, *, probe_timeout: float = 1.2) -> int:
    """Return the relay browser's real, currently-serving CDP port, else 0.
    Never trusts the file blindly - verifies /json/version on the recorded port."""
    try:
        raw = json.loads(_cdp_state_file(base_dir).read_text(encoding="utf-8"))
        port = int(raw.get("port") or 0)
    except (OSError, ValueError, TypeError):
        return 0
    if port <= 0:
        return 0
    if probe_cdp_endpoint(port, timeout_sec=probe_timeout).get("reachable"):
        return port
    return 0


def find_gemini_page(port: int, *, timeout: float = 3.0) -> str:
    """webSocketDebuggerUrl of a live gemini.google.com page target, else ''."""
    try:
        targets = _http_get_json(f"http://127.0.0.1:{int(port)}/json", timeout=timeout)
    except Exception:
        return ""
    if not isinstance(targets, list):
        return ""
    for t in targets:
        if (
            isinstance(t, dict)
            and t.get("type") == "page"
            and str(t.get("url") or "").startswith("https://gemini.google.com")
        ):
            ws = str(t.get("webSocketDebuggerUrl") or "")
            if ws.startswith(("ws://127.0.0.1", "ws://localhost")):
                return ws
    return ""


def ensure_gemini_page(port: int, *, settle_sec: float = 12.0, timeout: float = 3.0) -> str:
    """Return a gemini page target ws url, opening the app tab via the browser
    endpoint when needed (fresh profile -> SPA boot takes a few seconds)."""
    ws = find_gemini_page(port, timeout=timeout)
    if ws:
        return ws
    try:
        ver = _http_get_json(f"http://127.0.0.1:{int(port)}/json/version", timeout=timeout)
        bws = str((ver or {}).get("webSocketDebuggerUrl") or "")
    except Exception:
        return ""
    if not bws.startswith(("ws://127.0.0.1", "ws://localhost")):
        return ""
    try:
        cdp_call(bws, "Target.createTarget", {"url": GEMINI_LOGIN_URL}, timeout=6.0)
    except Exception:
        return ""
    deadline = time.monotonic() + max(2.0, float(settle_sec))
    while time.monotonic() < deadline:
        ws = find_gemini_page(port, timeout=timeout)
        if ws:
            return ws
        time.sleep(0.8)
    return ""


def page_fetch(
    ws_url: str,
    url: str,
    headers: dict[str, str],
    body: str,
    *,
    timeout: float = 180.0,
) -> tuple[int, str] | None:
    """POST from INSIDE the logged-in browser page (Runtime.evaluate + fetch).

    The request carries the real browser fingerprint (TLS/HTTP2/JA3, headers,
    cookies, JS-origin session signals) - what makes Google's bot scoring treat
    it as the same client as manual chat. Returns (status, body_text) or None
    when the call could not be made (caller falls back to plain HTTP)."""
    expr = (
        "(async () => {"
        "try {"
        f"const r = await fetch({json.dumps(url)}, {{method:'POST', headers:{json.dumps(headers)},"
        f" body:{json.dumps(body)}, credentials:'include'}});"
        "const t = await r.text();"
        "return JSON.stringify({status: r.status, body: t});"
        "} catch (e) { return JSON.stringify({status: 0, err: String(e)}); }"
        "})()"
    )
    try:
        res = cdp_call(
            ws_url,
            "Runtime.evaluate",
            {"expression": expr, "awaitPromise": True, "returnByValue": True},
            timeout=max(5.0, float(timeout)),
        )
    except Exception:
        return None
    # cdp_call already unwraps one level: res == {"result": {"type":..., "value":...}}
    inner = (res or {}).get("result") if isinstance(res, dict) else None
    value = (inner or {}).get("value") if isinstance(inner, dict) else None
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = json.loads(value)
        status = int(parsed.get("status") or 0)
        text = str(parsed.get("body") or "")
        if status <= 0 and parsed.get("err"):
            last_page_fetch_error = str(parsed.get("err"))[:200]
            globals()["_LAST_PAGE_FETCH_ERR"] = last_page_fetch_error
        return (status, text) if status > 0 else None
    except (json.JSONDecodeError, ValueError, TypeError):
        return None


def _recover_live_browser_port(profile_dir: Path, base_dir: Path | str | None) -> int:
    """Find an ALREADY-running Chromium-family browser attached to this relay
    profile (single-instance forward case): read its --remote-debugging-port
    from the process command line and verify DevTools answers on it."""
    try:
        import subprocess as _sp

        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='brave.exe' or Name='chrome.exe' "
            "or Name='msedge.exe' or Name='chromium.exe'\" | "
            "ForEach-Object { $_.CommandLine }"
        )
        out = _sp.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=8,
        ).stdout or ""
    except Exception:
        return 0
    prof_key = str(profile_dir).replace("\\", "/").lower().rstrip("/")
    for line in out.splitlines():
        cl = str(line or "")
        low = cl.replace("\\", "/").lower()
        if "remote-debugging-port=" not in low or prof_key not in low:
            continue
        try:
            port = int(low.split("remote-debugging-port=", 1)[1].split()[0].strip('"\''))
        except (ValueError, IndexError):
            continue
        if port > 0 and probe_cdp_endpoint(port, timeout_sec=1.2).get("reachable"):
            return port
    return 0


def launch_relay_browser_keepalive(
    base_dir: Path | str | None = None,
    *,
    account_id: str | None = None,
    headless: bool = True,
    wait_sec: float = 15.0,
) -> int:
    """Start (or reuse) the relay browser as a TRANSPORT HOST and keep it open.

    Unlike the login flow (which closes the browser after capturing cookies),
    this instance stays alive so page_fetch has a real browser context to run
    in - the fix for per-account bot-scoring of non-browser HTTP clients.
    Returns the live CDP port, 0 on failure."""
    live = get_active_cdp_port(base_dir)
    if live:
        return live
    browser = find_cdp_browser()
    if browser is None:
        return 0
    browser_name, browser_path = browser
    from . import web_relay_store

    eff_acct = account_id or web_relay_store.get_active_account_id(base_dir) or ""
    try:
        profile_dir = web_relay_store.resolve_account_browser_profile(eff_acct, base_dir=None)
    except Exception:
        return 0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    cmd = [
        str(browser_path),
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-allow-origins=http://127.0.0.1:{port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        cmd.extend(["--headless=new", "--disable-gpu"])
    cmd.append(GEMINI_LOGIN_URL)
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError:
        return 0
    # Only claim the port in state once OUR process demonstrably serves
    # DevTools. If our launch exited fast (single-instance forward to an
    # already-running browser on this profile), recover that instance's port
    # from its DevToolsActivePort file instead of poisoning the state.
    deadline = time.monotonic() + max(2.0, float(wait_sec))
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            recovered = 0
            dap = Path(profile_dir) / "DevToolsActivePort"
            try:
                if dap.is_file():
                    first = dap.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
                    recovered = int(first)
            except (OSError, ValueError):
                recovered = 0
            if recovered <= 0 or not probe_cdp_endpoint(recovered, timeout_sec=1.2).get("reachable"):
                # headless=new may not write DevToolsActivePort: recover the
                # live instance's port from its process command line instead.
                recovered = _recover_live_browser_port(Path(profile_dir), base_dir)
            if recovered > 0:
                _write_cdp_state(recovered, eff_acct, base_dir)
                return recovered
            return 0
        try:
            if probe_cdp_endpoint(port, timeout_sec=1.0).get("reachable"):
                _write_cdp_state(port, eff_acct, base_dir)
                return port
        except Exception:
            pass
        time.sleep(0.5)
    return 0


def ensure_relay_browser(base_dir: Path | str | None = None, *, wait_sec: float = 15.0) -> int:
    """Transport entry point: live CDP port, launching the keepalive browser once."""
    port = get_active_cdp_port(base_dir)
    if port:
        return port
    return launch_relay_browser_keepalive(base_dir, wait_sec=wait_sec)


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get_json(url: str, timeout: float = _CDP_HTTP_TIMEOUT_S) -> Any:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def probe_cdp_endpoint(
    port: int = 9222,
    *,
    host: str = "127.0.0.1",
    timeout_sec: float = 1.5,
) -> dict[str, Any]:
    """Passively probe a loopback CDP `/json/version` endpoint without launching a browser."""
    endpoint = f"http://{host}:{int(port)}/json/version"
    t0 = time.monotonic()
    try:
        ver = _http_get_json(endpoint, timeout=max(0.1, float(timeout_sec)))
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        if not isinstance(ver, dict):
            return {
                "reachable": False,
                "endpoint": endpoint,
                "browser": "",
                "error": f"unexpected_response:{type(ver).__name__}",
                "latency_ms": latency_ms,
            }
        return {
            "reachable": True,
            "endpoint": endpoint,
            "browser": str(ver.get("Browser") or ver.get("User-Agent") or ""),
            "error": "",
            "latency_ms": latency_ms,
        }
    except Exception as exc:
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return {
            "reachable": False,
            "endpoint": endpoint,
            "browser": "",
            "error": str(exc),
            "latency_ms": latency_ms,
        }


def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    length = len(payload)
    mask_key = os.urandom(4)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _recv_exact(sock: socket.socket, buf: bytearray, n: int) -> bytes:
    while len(buf) < n:
        chunk = sock.recv(max(4096, n - len(buf)))
        if not chunk:
            raise ConnectionError("CDP WebSocket closed unexpectedly")
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


def _ws_recv_frame(sock: socket.socket, buf: bytearray) -> tuple[bool, int, bytes]:
    b0, b1 = _recv_exact(sock, buf, 2)
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _recv_exact(sock, buf, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _recv_exact(sock, buf, 8))
    mask_key = _recv_exact(sock, buf, 4) if masked else b""
    payload = _recv_exact(sock, buf, length) if length else b""
    if masked and payload:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return fin, opcode, payload


def cdp_call(ws_url: str, method: str, params: dict[str, Any] | None = None, *, timeout: float = 5.0) -> dict[str, Any]:
    """Execute one CDP JSON-RPC command over a loopback ws:// endpoint."""
    parsed = urllib.parse.urlparse(ws_url)
    if parsed.scheme != "ws" or parsed.hostname not in {"127.0.0.1", "localhost"} or not parsed.port:
        raise ValueError(f"Refusing non-loopback CDP WebSocket URL: {ws_url}")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    expected_accept = base64.b64encode(hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()).decode("ascii")

    deadline = time.monotonic() + max(0.2, float(timeout))

    def _remaining_timeout() -> float:
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise TimeoutError(f"CDP {method} timed out after {timeout:.1f}s")
        return max(0.05, rem)

    with socket.create_connection((parsed.hostname, parsed.port), timeout=_remaining_timeout()) as sock:
        sock.settimeout(_remaining_timeout())
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port}\r\n"
            f"Origin: http://{parsed.hostname}:{parsed.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            sock.settimeout(_remaining_timeout())
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP handshake closed before headers completed")
            buf.extend(chunk)
            if len(buf) > 32768:
                raise ValueError("CDP handshake headers too large")

        sep = buf.index(b"\r\n\r\n")
        raw_hdr = bytes(buf[:sep]).decode("latin-1", errors="replace")
        del buf[: sep + 4]
        status_line = raw_hdr.split("\r\n", 1)[0]
        if " 101 " not in status_line:
            raise ConnectionError(f"CDP WebSocket handshake rejected: {status_line}")

        accept_ok = False
        for line in raw_hdr.split("\r\n")[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip().lower() == "sec-websocket-accept" and v.strip() == expected_accept:
                    accept_ok = True
                    break
        if not accept_ok:
            raise ConnectionError("CDP WebSocket Sec-WebSocket-Accept mismatch")

        req_id = 1
        cmd = json.dumps({"id": req_id, "method": method, "params": params or {}}).encode("utf-8")
        sock.settimeout(_remaining_timeout())
        _ws_send_frame(sock, 0x1, cmd)

        frag_chunks: list[bytes] = []
        while True:
            sock.settimeout(_remaining_timeout())
            fin, opcode, payload = _ws_recv_frame(sock, buf)
            if opcode == 0x9:  # Ping
                sock.settimeout(_remaining_timeout())
                _ws_send_frame(sock, 0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise ConnectionError("CDP WebSocket closed before response")
            if opcode in {0x1, 0x2}:
                frag_chunks = [payload]
            elif opcode == 0x0:
                frag_chunks.append(payload)
            else:
                continue
            if not fin:
                continue

            msg_text = b"".join(frag_chunks).decode("utf-8", errors="replace")
            frag_chunks.clear()
            msg = json.loads(msg_text)
            if msg.get("id") != req_id:
                continue
            if "error" in msg and msg["error"]:
                raise RuntimeError(f"CDP {method} failed: {msg['error']}")
            result = msg.get("result")
            return result if isinstance(result, dict) else {}


def build_cookie_header_from_cdp(cookies: list[dict[str, Any]], *, now: float | None = None) -> str:
    """Filter CDP cookie objects to Google/Gemini domains and format a Cookie header."""
    cur_ts = time.time() if now is None else now
    selected: dict[str, tuple[int, str]] = {}
    for item in cookies:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain") or "").strip().lower()
        prio = _domain_priority(domain)
        if prio <= 0:
            continue
        expires = item.get("expires")
        if isinstance(expires, (int, float)) and expires > 0 and expires < cur_ts:
            continue
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "")
        if not name or "\r" in name or "\n" in name or ";" in name or "=" in name:
            continue
        if "\r" in value or "\n" in value or ";" in value:
            continue
        prev = selected.get(name)
        if prev is None or prio > prev[0]:
            selected[name] = (prio, value)
    return "; ".join(f"{k}={v}" for k, (_, v) in selected.items())


def inspect_cdp_port(port: int, *, timeout: float = _CDP_HTTP_TIMEOUT_S) -> tuple[list[str], str]:
    """Return (page_urls, google_cookie_header) from a running CDP loopback port."""
    deadline = time.monotonic() + max(0.5, float(timeout))

    def _rem() -> float:
        return max(0.2, deadline - time.monotonic())

    targets_raw = _http_get_json(f"http://127.0.0.1:{port}/json/list", timeout=_rem())
    targets = targets_raw if isinstance(targets_raw, list) else []
    page_targets = [
        t for t in targets
        if isinstance(t, dict) and t.get("type") == "page" and str(t.get("webSocketDebuggerUrl") or "").startswith("ws://")
    ]
    page_urls = [str(t.get("url") or "") for t in page_targets]

    def _target_rank(t: dict[str, Any]) -> tuple[int, int]:
        ws = str(t.get("webSocketDebuggerUrl") or "")
        u = str(t.get("url") or "").lower()
        in_cd = 1 if _is_target_in_cooldown(ws) > 0.0 else 0
        if "gemini.google.com" in u:
            return (in_cd, 0)
        if "google.com" in u:
            return (in_cd, 1)
        return (in_cd, 2)

    ordered_targets = sorted(page_targets, key=_target_rank)
    healthy_targets = [t for t in ordered_targets if _is_target_in_cooldown(str(t.get("webSocketDebuggerUrl") or "")) <= 0.0]
    candidate_targets = healthy_targets if healthy_targets else ordered_targets[:1]

    cookies: list[dict[str, Any]] = []
    for t in candidate_targets:
        if time.monotonic() >= deadline:
            break
        ws_url = str(t.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            continue
        try:
            res = cdp_call(ws_url, "Network.getAllCookies", timeout=_rem())
            raw_c = res.get("cookies")
            if isinstance(raw_c, list):
                _record_target_outcome(ws_url, ok=True)
                cookies = raw_c
                if cookies:
                    break
        except (OSError, TimeoutError, ConnectionError, json.JSONDecodeError, ValueError, RuntimeError) as exc:
            _record_target_outcome(ws_url, ok=False, error=str(exc))
            cookies = []

    if not cookies and time.monotonic() < deadline:
        ver = _http_get_json(f"http://127.0.0.1:{port}/json/version", timeout=_rem())
        bws = str((ver or {}).get("webSocketDebuggerUrl") or "") if isinstance(ver, dict) else ""
        if bws.startswith("ws://") and _is_target_in_cooldown(bws) <= 0.0:
            try:
                res = cdp_call(bws, "Storage.getCookies", timeout=_rem())
                raw_c = res.get("cookies")
                if isinstance(raw_c, list):
                    _record_target_outcome(bws, ok=True)
                    cookies = raw_c
            except (OSError, TimeoutError, ConnectionError, json.JSONDecodeError, ValueError, RuntimeError) as exc:
                _record_target_outcome(bws, ok=False, error=str(exc))
                cookies = []

    return page_urls, build_cookie_header_from_cdp(cookies)


def _close_cdp_browser(port: int, proc: subprocess.Popen[Any] | None) -> None:
    if port > 0:
        try:
            ver = _http_get_json(f"http://127.0.0.1:{port}/json/version", timeout=1.5)
            bws = str((ver or {}).get("webSocketDebuggerUrl") or "") if isinstance(ver, dict) else ""
            if bws.startswith("ws://"):
                cdp_call(bws, "Browser.close", timeout=1.5)
        except Exception:
            pass
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


class BrowserLoginManager:
    """Manages an interactive Chromium CDP login flow for Gemini Web Relay."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[Any] | None = None
        self._port: int = 0
        self._state: dict[str, Any] = {
            "status": "idle",
            "active": False,
            "message": "",
            "error": "",
            "browser_name": "",
            "browser_path": "",
            "account_email": "",
            "models_count": 0,
            "started_at": 0.0,
            "finished_at": 0.0,
        }

    def status(self) -> dict[str, Any]:
        browser = find_cdp_browser()
        with self._lock:
            snap = dict(self._state)
        snap["browser_detected"] = browser[0] if browser else ""
        snap["browser_available"] = browser is not None
        if browser and not snap.get("browser_path"):
            snap["browser_path"] = str(browser[1])
        return snap

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            self._cancel_event.set()
            proc = self._proc
            port = self._port
            if self._state.get("active"):
                self._state.update({
                    "status": "cancelled",
                    "active": False,
                    "message": "Browser login cancelled.",
                    "finished_at": time.time(),
                })
        _close_cdp_browser(port, proc)
        return self.status()

    def start(
        self,
        *,
        authuser: str = "0",
        timeout_seconds: float = DEFAULT_LOGIN_TIMEOUT_S,
        account_id: str | None = None,
        base_dir: Path | str | None = None,
        headless: bool = False,
        if_idle: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if if_idle and self._state.get("active"):
                return dict(self._state)

        browser = find_cdp_browser()
        if browser is None:
            raise FileNotFoundError(
                "No Chromium browser (Chrome/Edge/Brave) found. "
                "Install Chrome/Edge or set FROSTBYTE_CDP_BROWSER."
            )
        browser_name, browser_path = browser

        with self._lock:
            prev_proc = self._proc
            prev_port = self._port
            if self._state.get("active"):
                self._cancel_event.set()
        if prev_proc is not None or prev_port:
            _close_cdp_browser(prev_port, prev_proc)

        eff_acct = (
            web_relay_store.validate_account_id(account_id)
            if account_id
            else web_relay_store.get_active_account_id(base_dir)
        )
        profile_dir = web_relay_store.resolve_account_browser_profile(eff_acct, base_dir=base_dir)

        # An explicit interactive login must own the profile so the user gets a
        # window they can actually type into. If a headless transport/keepalive
        # browser is already bound to this profile, Chromium's single-instance
        # handoff makes our freshly-launched process forward the URL and exit
        # immediately - no visible window, and the poll loop used to report the
        # bogus "Browser window closed before Gemini login completed". Free the
        # profile first. Background cookie refreshes (if_idle=True) are left
        # untouched so the transport host is not churned.
        if not if_idle:
            try:
                stale = _recover_live_browser_port(profile_dir, base_dir)
            except Exception:
                stale = 0
            if stale:
                try:
                    _close_cdp_browser(int(stale), None)
                    _write_cdp_state(0, "", base_dir)
                except Exception:
                    pass
                time.sleep(0.8)

        port = _allocate_loopback_port()

        target_url = GEMINI_LOGIN_URL
        if authuser and authuser != "0":
            target_url = f"https://gemini.google.com/u/{urllib.parse.quote(authuser)}/app"

        cmd = [
            str(browser_path),
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-allow-origins=http://127.0.0.1:{port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if headless:
            cmd.extend(["--headless=new", "--disable-gpu"])
        cmd.append(target_url)
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )

        cancel_ev = threading.Event()
        with self._lock:
            self._cancel_event = cancel_ev
            self._proc = proc
            self._port = port
            self._state = {
                "status": "waiting_login",
                "active": True,
                "account_id": eff_acct,
                "message": f"Opened {browser_name} for account '{eff_acct}'. Sign in to Google & wait for Gemini to load...",
                "error": "",
                "browser_name": browser_name,
                "browser_path": str(browser_path),
                "account_email": "",
                "models_count": 0,
                "started_at": time.time(),
                "finished_at": 0.0,
            }
        _write_cdp_state(port, eff_acct, base_dir)

        worker = threading.Thread(
            target=self._poll_loop,
            args=(proc, port, authuser, float(timeout_seconds), base_dir, cancel_ev, eff_acct, profile_dir),
            daemon=True,
        )
        with self._lock:
            self._thread = worker
        worker.start()
        return self.status()

    def _poll_loop(
        self,
        proc: subprocess.Popen[Any],
        port: int,
        authuser: str,
        timeout_seconds: float,
        base_dir: Path | str | None,
        cancel_ev: threading.Event,
        account_id: str | None = None,
        profile_dir: Path | str | None = None,
    ) -> None:
        deadline = time.monotonic() + max(10.0, timeout_seconds)
        last_cookie_sig = ""
        last_verify_ts = 0.0
        proc_dead_since = 0.0
        adopted = False
        try:
            while not cancel_ev.is_set() and time.monotonic() < deadline:
                if (not adopted) and proc.poll() is not None:
                    # Brave/Chrome single-instance handoff: a browser already owns
                    # this profile, so the freshly-launched process forwards the URL
                    # and exits immediately. Before declaring the user closed the
                    # window, adopt the already-running relay browser's live port -
                    # it is the one that holds the Gemini cookies.
                    if profile_dir is not None:
                        try:
                            live = _recover_live_browser_port(Path(profile_dir), base_dir)
                        except Exception:
                            live = 0
                        if live and int(live) != int(port):
                            port = int(live)
                            adopted = True
                            with self._lock:
                                if self._cancel_event is cancel_ev and self._state.get("active"):
                                    self._port = port
                                    self._state.update({
                                        "port": port,
                                        "message": (
                                            "Reusing the relay browser already running for this "
                                            "profile; waiting for Gemini to load..."
                                        ),
                                    })
                            try:
                                _write_cdp_state(port, account_id, base_dir)
                            except Exception:
                                pass
                            continue
                    # No live browser to adopt: give the handoff a brief grace so
                    # recovery above wins the race, then report the real close.
                    if proc_dead_since == 0.0:
                        proc_dead_since = time.monotonic()
                        cancel_ev.wait(0.6)
                        continue
                    if time.monotonic() - proc_dead_since >= 3.0:
                        with self._lock:
                            if self._cancel_event is cancel_ev and self._state.get("active"):
                                self._state.update({
                                    "status": "error",
                                    "active": False,
                                    "error": "Browser window closed before Gemini login completed.",
                                    "message": "Browser closed before login finished.",
                                    "finished_at": time.time(),
                                })
                        return

                try:
                    page_urls, cookie_str = inspect_cdp_port(port)
                except (OSError, urllib.error.URLError, json.JSONDecodeError, ConnectionError, ValueError, RuntimeError):
                    cancel_ev.wait(1.2)
                    continue

                if cookie_str:
                    cdict = web_relay_client.cookie_to_dict(cookie_str)
                    health = web_relay_client.check_cookie_health(cdict)
                    parsed_hosts = {
                        (urllib.parse.urlparse(u).hostname or "").lower()
                        for u in page_urls
                        if u
                    }
                    on_gemini = "gemini.google.com" in parsed_hosts
                    if health.get("has_1psid") and on_gemini:
                        sig = hashlib.sha256(cookie_str.encode("utf-8")).hexdigest()[:16]
                        now_m = time.monotonic()
                        if sig != last_cookie_sig or (now_m - last_verify_ts) >= 6.0:
                            last_cookie_sig = sig
                            last_verify_ts = now_m
                            with self._lock:
                                if self._cancel_event is cancel_ev and self._state.get("active"):
                                    self._state.update({
                                        "status": "extracting",
                                        "message": "Captured cookies; verifying Gemini Web session...",
                                    })
                            try:
                                sync_kw: dict[str, Any] = {
                                    "authuser": authuser,
                                    "base_dir": base_dir,
                                }
                                if account_id and account_id != web_relay_store.get_active_account_id(base_dir):
                                    sync_kw["account_id"] = account_id
                                synced = web_relay_client.sync_session(cookie_str, **sync_kw)
                            except Exception:
                                synced = {"logged_in": False}
                            if synced.get("logged_in"):
                                web_relay_store.save_cookie(cookie_str, base_dir=base_dir, account_id=account_id)
                                web_relay_store.mark_cdp_refreshed(base_dir=base_dir, account_id=account_id)
                                email = str(synced.get("account_email") or "")
                                mcount = len(synced.get("available_models") or [])
                                with self._lock:
                                    if self._cancel_event is cancel_ev:
                                        self._state.update({
                                            "status": "logged_in",
                                            "active": False,
                                            "account_email": email,
                                            "models_count": mcount,
                                            "error": "",
                                            "message": (
                                                f"Logged in as {email} ({mcount} models synced)."
                                                if email
                                                else f"Logged in ({mcount} models synced)."
                                            ),
                                            "finished_at": time.time(),
                                        })
                                        self._proc = None
                                        self._port = 0
                                _close_cdp_browser(port, proc)
                                _write_cdp_state(0, "", base_dir)
                                return

                cancel_ev.wait(1.5)

            if not cancel_ev.is_set():
                with self._lock:
                    if self._cancel_event is cancel_ev and self._state.get("active"):
                        self._state.update({
                            "status": "error",
                            "active": False,
                            "error": "Timed out waiting for Gemini login in browser.",
                            "message": "Login timed out.",
                            "finished_at": time.time(),
                        })
                        self._proc = None
                        self._port = 0
                _close_cdp_browser(port, proc)
                _write_cdp_state(0, "", base_dir)
        except Exception as exc:
            with self._lock:
                if self._cancel_event is cancel_ev and self._state.get("active"):
                    self._state.update({
                        "status": "error",
                        "active": False,
                        "error": str(exc),
                        "message": f"Browser login failed: {exc}",
                        "finished_at": time.time(),
                    })


_DEFAULT_MANAGER = BrowserLoginManager()
_ENSURE_SESSION_LOCK = threading.Lock()
_LAST_INTERACTIVE_LOGIN_TS = 0.0


def start_browser_login(
    *,
    authuser: str = "0",
    timeout_seconds: float = DEFAULT_LOGIN_TIMEOUT_S,
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    headless: bool = False,
    if_idle: bool = False,
) -> dict[str, Any]:
    return _DEFAULT_MANAGER.start(
        authuser=authuser,
        timeout_seconds=timeout_seconds,
        account_id=account_id,
        base_dir=base_dir,
        headless=headless,
        if_idle=if_idle,
    )


def get_browser_login_status() -> dict[str, Any]:
    return _DEFAULT_MANAGER.status()


def cancel_browser_login() -> dict[str, Any]:
    return _DEFAULT_MANAGER.cancel()


def login_via_browser_blocking(
    *,
    authuser: str = "0",
    timeout_seconds: float = DEFAULT_LOGIN_TIMEOUT_S,
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    headless: bool = False,
) -> dict[str, Any]:
    """CLI helper: launch browser CDP login and block until completion or timeout."""
    start_browser_login(
        authuser=authuser,
        timeout_seconds=timeout_seconds,
        account_id=account_id,
        base_dir=base_dir,
        headless=headless,
    )
    deadline = time.monotonic() + max(10.0, timeout_seconds) + 5.0
    while time.monotonic() < deadline:
        st = get_browser_login_status()
        if not st.get("active"):
            return st
        time.sleep(0.5)
    return cancel_browser_login()


def ensure_web_relay_session(
    *,
    interactive_fallback: bool = True,
    authuser: str = "0",
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    interactive_cooldown_sec: float = 1800.0,
    headless_timeout_sec: float = 18.0,
    force_cdp: bool = False,
) -> dict[str, Any]:
    """Single-flight session keepalive: 1) optional cookie sync -> 2) silent headless CDP -> 3) interactive CDP."""
    global _LAST_INTERACTIVE_LOGIN_TS
    if not _ENSURE_SESSION_LOCK.acquire(blocking=False):
        return {"status": "busy", "method": "skipped_overlap", "logged_in": False}
    try:
        cur_status = get_browser_login_status()
        if cur_status.get("active"):
            return {"status": "waiting_login", "method": "already_active", "logged_in": False}

        eff_acct = (
            web_relay_store.validate_account_id(account_id)
            if account_id
            else web_relay_store.get_active_account_id(base_dir)
        )
        # 1) Fast HTTP keepalive using existing saved cookie (skipped when force_cdp=True)
        ck = web_relay_store.load_cookie(base_dir, account_id=eff_acct)
        if ck and not force_cdp:
            try:
                synced = web_relay_client.sync_session(cookie_str=ck, authuser=authuser, account_id=eff_acct, base_dir=base_dir)
                if synced.get("logged_in"):
                    return {
                        "status": "logged_in",
                        "method": "sync_session",
                        "logged_in": True,
                        "account_id": eff_acct,
                        "account_email": str(synced.get("account_email") or ""),
                    }
            except Exception:
                pass

        if find_cdp_browser() is None:
            return {"status": "skipped", "method": "no_browser", "logged_in": False}

        # 2) Silent headless CDP refresh if persistent profile already exists
        profile_dir = web_relay_store.resolve_account_browser_profile(eff_acct, base_dir=base_dir, ensure=False)
        if profile_dir.is_dir():
            try:
                res_hl = login_via_browser_blocking(
                    authuser=authuser,
                    timeout_seconds=headless_timeout_sec,
                    account_id=eff_acct,
                    base_dir=base_dir,
                    headless=True,
                )
                if res_hl.get("status") == "logged_in":
                    web_relay_store.mark_cdp_refreshed(base_dir=base_dir, account_id=eff_acct)
                    return {
                        "status": "logged_in",
                        "method": "cdp_headless",
                        "logged_in": True,
                        "account_id": eff_acct,
                        "account_email": str(res_hl.get("account_email") or ""),
                    }
            except Exception:
                pass

        # 3) Non-blocking visible CDP login window (cooldown-guarded)
        if interactive_fallback:
            now_m = time.monotonic()
            if _LAST_INTERACTIVE_LOGIN_TS <= 0.0 or (now_m - _LAST_INTERACTIVE_LOGIN_TS) >= max(60.0, float(interactive_cooldown_sec)):
                _LAST_INTERACTIVE_LOGIN_TS = now_m
                st_int = start_browser_login(
                    authuser=authuser,
                    timeout_seconds=DEFAULT_LOGIN_TIMEOUT_S,
                    account_id=eff_acct,
                    base_dir=base_dir,
                    headless=False,
                    if_idle=True,
                )
                return {
                    "status": str(st_int.get("status") or "waiting_login"),
                    "method": "cdp_interactive",
                    "logged_in": False,
                    "message": str(st_int.get("message") or ""),
                }
            return {"status": "cooldown", "method": "interactive_cooldown", "logged_in": False}

        return {"status": "expired", "method": "headless_failed", "logged_in": False}
    finally:
        _ENSURE_SESSION_LOCK.release()


_CDP_USE_LOCK = threading.Lock()


def maybe_refresh_cdp_before_use(
    *,
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    max_uses: int | None = None,
    force: bool = False,
    interactive_fallback: bool = True,
    headless_timeout_sec: float = 18.0,
) -> dict[str, Any]:
    """Trigger CDP cookie refresh before Web Relay use on first use or every `max_uses` (default 1) uses."""
    with _CDP_USE_LOCK:
        eff_acct = (
            web_relay_store.validate_account_id(account_id)
            if account_id
            else web_relay_store.get_active_account_id(base_dir)
        )
        need_cdp, uses, reason = web_relay_store.should_trigger_cdp_refresh(
            max_uses=max_uses,
            base_dir=base_dir,
            account_id=eff_acct,
        )
        if not force and not need_cdp:
            return {"triggered": False, "status": "fresh", "uses": uses, "reason": ""}
        eff_reason = "forced" if force and not reason else reason
        try:
            res = ensure_web_relay_session(
                interactive_fallback=interactive_fallback,
                account_id=eff_acct,
                base_dir=base_dir,
                headless_timeout_sec=headless_timeout_sec,
                force_cdp=True,
            )
            return {"triggered": True, "uses": uses, "reason": eff_reason, **res}
        except Exception as exc:
            return {"triggered": True, "uses": uses, "reason": eff_reason, "status": "error", "logged_in": False, "error": str(exc)}


def start_web_relay_keepalive_thread(
    *,
    stop_event: threading.Event,
    base_dir: Path | str | None = None,
    auto_cdp_login: bool = True,
    interval_minutes: float = 5.0,
    startup_delay_sec: float = 1.0,
    on_log: Any = None,
) -> threading.Thread:
    """Spawn a daemon thread that verifies/refreshes Gemini Web session at startup and periodically."""
    interval_sec = max(60.0, float(interval_minutes) * 60.0) if interval_minutes > 0 else 0.0

    def _emit(msg: str) -> None:
        if callable(on_log):
            try:
                on_log(msg)
            except Exception:
                pass

    def _loop() -> None:
        if startup_delay_sec > 0 and stop_event.wait(startup_delay_sec):
            return
        first_run = True
        while not stop_event.is_set():
            try:
                res = ensure_web_relay_session(
                    interactive_fallback=bool(auto_cdp_login),
                    base_dir=base_dir,
                )
                method = str(res.get("method") or "")
                if res.get("logged_in"):
                    if first_run or method == "cdp_headless":
                        email = str(res.get("account_email") or "").strip()
                        who = f" ({email})" if email else ""
                        _emit(f"[ok] Web Relay session active via {method}{who}")
                    # The relay transport is pure HTTP (batchexecute) and needs NO
                    # live browser; the login flow intentionally CLOSES its browser
                    # after capturing cookies. So do not treat a dead CDP port as a
                    # fault (that caused launch/close churn). Refresh via the browser
                    # only when the stored cookie is actually stale.
                    if auto_cdp_login:
                        try:
                            ck_age = time.time() - web_relay_store.cookie_file_path(base_dir).stat().st_mtime
                            if ck_age > max(300.0, float(os.environ.get("FROSTBYTE_CDP_COOKIE_MAX_AGE_SEC", "1200"))):
                                _emit(f"[info] Relay cookie stale ({int(ck_age)}s); refreshing via CDP browser.")
                                launch = start_browser_login(if_idle=True, base_dir=base_dir)
                                if isinstance(launch, dict) and str(launch.get("status") or "") in ("failed", "error"):
                                    _emit(f"[warn] Relay browser refresh launch failed: {launch.get('error') or launch}")
                        except Exception as exc:
                            _emit(f"[warn] Relay browser refresh error: {exc}")
                elif method == "cdp_interactive":
                    _emit("[info] Gemini Web session expired; opened CDP browser login window.")
                elif first_run and method == "no_browser":
                    _emit("[warn] Auto-CDP login skipped: Chromium/Edge browser not found.")
            except Exception as exc:
                if first_run:
                    _emit(f"[warn] Web Relay keepalive error: {exc}")
            first_run = False
            if interval_sec <= 0.0:
                return
            if stop_event.wait(interval_sec):
                return

    t = threading.Thread(target=_loop, name="frostbyte-web-relay-keepalive", daemon=True)
    t.start()
    return t
