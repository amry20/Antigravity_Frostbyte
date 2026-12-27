"""Provider transport: never forward credentials or request bodies via redirects.

Supports HTTP/HTTPS and pure-stdlib SOCKS5/SOCKS5H proxies while always
bypassing loopback targets and honoring NO_PROXY / no_proxy.
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import socket
import ssl
import struct
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import unquote, urlparse


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Provider redirects are not allowed", headers, fp)


def _is_loopback_target(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").strip().lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def should_bypass_proxy(url: str, no_proxy: str | None = None) -> bool:
    """Return True if *url* should bypass outbound proxies (loopback or NO_PROXY match)."""
    if _is_loopback_target(url):
        return True
    raw_no_proxy = no_proxy if no_proxy is not None else (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "")
    if not raw_no_proxy.strip():
        return False
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    host_ip = None
    try:
        host_ip = ipaddress.ip_address(host)
    except ValueError:
        host_ip = None

    for item in raw_no_proxy.split(","):
        entry = item.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        entry_host = entry
        entry_port: int | None = None
        if entry.startswith("["):
            bracket_end = entry.find("]")
            if bracket_end != -1:
                entry_host = entry[1:bracket_end]
                rest = entry[bracket_end + 1:]
                if rest.startswith(":") and rest[1:].isdigit():
                    entry_port = int(rest[1:])
        elif "/" not in entry and entry.count(":") == 1:
            h_part, p_part = entry.rsplit(":", 1)
            if p_part.isdigit():
                entry_host = h_part
                entry_port = int(p_part)
        if entry_port is not None and entry_port != port:
            continue
        if "/" in entry_host and host_ip is not None:
            try:
                if host_ip in ipaddress.ip_network(entry_host, strict=False):
                    return True
            except ValueError:
                pass
            continue
        pattern = entry_host.lstrip(".").rstrip(".")
        if not pattern:
            continue
        if host == pattern or host.endswith("." + pattern):
            return True
    return False


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("SOCKS5 proxy closed connection unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _connect_via_socks5(
    target_host: str,
    target_port: int,
    proxy_url: str,
    timeout: float,
) -> socket.socket:
    """Establish a TCP tunnel through a SOCKS5/SOCKS5H proxy (RFC 1928/1929)."""
    parsed = urlparse(proxy_url)
    scheme = (parsed.scheme or "").lower()
    proxy_host = parsed.hostname or ""
    proxy_port = parsed.port or 1080
    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else None

    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        # 1. Greeting / auth negotiation
        methods = [0x00]
        if username is not None:
            methods.append(0x02)
        sock.sendall(bytes([0x05, len(methods), *methods]))
        ver, chosen = _recv_exact(sock, 2)
        if ver != 0x05 or chosen == 0xFF:
            raise OSError(f"SOCKS5 handshake rejected (ver={ver}, method={chosen})")
        if chosen == 0x02:
            u_bytes = (username or "").encode("utf-8")
            p_bytes = (password or "").encode("utf-8")
            if len(u_bytes) > 255 or len(p_bytes) > 255:
                raise OSError("SOCKS5 credentials exceed 255 bytes")
            sock.sendall(bytes([0x01, len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes)
            auth_ver, auth_status = _recv_exact(sock, 2)
            if auth_ver != 0x01 or auth_status != 0x00:
                raise OSError(f"SOCKS5 authentication failed (status={auth_status})")

        # 2. CONNECT request
        addr_payload: bytes
        if scheme == "socks5h":
            host_bytes = target_host.encode("idna")
            if len(host_bytes) > 255:
                raise OSError("Target hostname too long for SOCKS5H")
            addr_payload = bytes([0x03, len(host_bytes)]) + host_bytes
        else:
            # Resolve locally for socks5://, falling back to domain ATYP=0x03 if needed
            try:
                ip = ipaddress.ip_address(target_host)
            except ValueError:
                try:
                    resolved = socket.getaddrinfo(target_host, target_port, type=socket.SOCK_STREAM)
                    ip = ipaddress.ip_address(resolved[0][4][0])
                except Exception:
                    ip = None
            if ip is not None and ip.version == 4:
                addr_payload = bytes([0x01]) + ip.packed
            elif ip is not None and ip.version == 6:
                addr_payload = bytes([0x04]) + ip.packed
            else:
                host_bytes = target_host.encode("idna")
                addr_payload = bytes([0x03, len(host_bytes)]) + host_bytes

        sock.sendall(bytes([0x05, 0x01, 0x00]) + addr_payload + struct.pack("!H", int(target_port)))
        rep_ver, rep_code, _rsv, atyp = _recv_exact(sock, 4)
        if rep_ver != 0x05 or rep_code != 0x00:
            raise OSError(f"SOCKS5 CONNECT failed (reply={rep_code})")
        if atyp == 0x01:
            _recv_exact(sock, 4 + 2)
        elif atyp == 0x04:
            _recv_exact(sock, 16 + 2)
        elif atyp == 0x03:
            alen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, alen + 2)
        else:
            raise OSError(f"SOCKS5 unsupported address type: {atyp}")
        return sock
    except Exception:
        sock.close()
        raise


class _Socks5HTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int | None = None, *, proxy_url: str, **kwargs: Any) -> None:
        super().__init__(host, port, **kwargs)
        self._proxy_url = proxy_url

    def connect(self) -> None:
        self.sock = _connect_via_socks5(
            self.host,
            self.port or 80,
            self._proxy_url,
            self.timeout if isinstance(self.timeout, (int, float)) else 180.0,
        )


class _Socks5HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int | None = None, *, proxy_url: str, **kwargs: Any) -> None:
        super().__init__(host, port, **kwargs)
        self._proxy_url = proxy_url

    def connect(self) -> None:
        raw_sock = _connect_via_socks5(
            self.host,
            self.port or 443,
            self._proxy_url,
            self.timeout if isinstance(self.timeout, (int, float)) else 180.0,
        )
        ctx = self._context if getattr(self, "_context", None) is not None else ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)


class _Socks5HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, proxy_url: str) -> None:
        super().__init__()
        self._proxy_url = proxy_url

    def http_open(self, req):
        return self.do_open(
            lambda host, **kw: _Socks5HTTPConnection(host, proxy_url=self._proxy_url, **kw),
            req,
        )


class _Socks5HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy_url: str) -> None:
        super().__init__()
        self._proxy_url = proxy_url

    def https_open(self, req):
        return self.do_open(
            lambda host, **kw: _Socks5HTTPSConnection(host, proxy_url=self._proxy_url, **kw),
            req,
        )


def open_provider_request(
    request: urllib.request.Request,
    *,
    timeout: float = 180.0,
    proxy_url: str = "",
    no_proxy: str | None = None,
) -> Any:
    """Use configured HTTP/HTTPS/SOCKS5 proxy, bypass loopback/NO_PROXY, and reject redirects.

    Blocking even same-origin redirects avoids replaying non-idempotent POSTs and
    keeps the validated destination identical to the credential destination.
    """
    handlers: list[Any] = [_RejectRedirects()]
    clean_proxy = (proxy_url or "").strip()
    if clean_proxy:
        if should_bypass_proxy(request.full_url, no_proxy=no_proxy):
            # Explicitly disable inherited env proxies when bypassing (loopback / NO_PROXY).
            handlers.append(urllib.request.ProxyHandler({}))
        else:
            scheme = (urlparse(clean_proxy).scheme or "").lower()
            if scheme in {"socks5", "socks5h"}:
                # Disable urllib's default env ProxyHandler so HTTP_PROXY never hijacks SOCKS5.
                handlers.extend([
                    urllib.request.ProxyHandler({}),
                    _Socks5HTTPHandler(clean_proxy),
                    _Socks5HTTPSHandler(clean_proxy),
                ])
            else:
                handlers.append(urllib.request.ProxyHandler({"http": clean_proxy, "https": clean_proxy}))
    elif should_bypass_proxy(request.full_url, no_proxy=no_proxy):
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)
