"""Localhost browser CSRF & DNS-rebinding request guard for BYOM gateway & dashboard."""

from __future__ import annotations

import ipaddress
from typing import Mapping
from urllib.parse import urlsplit


def _extract_host_without_port(raw_host: str) -> str:
    """Extract bare hostname/IP from a Host header value (handling IPv6 brackets and ports)."""
    host = (raw_host or "").strip().lower()
    if not host:
        return ""
    if "/" in host or "@" in host or " " in host or "\t" in host:
        return ""
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return ""
        ip_part = host[1:end]
        rest = host[end + 1 :]
        if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
            return ""
        return ip_part
    if host.count(":") == 1:
        name, port = host.rsplit(":", 1)
        if not port.isdigit():
            return ""
        return name
    if host.count(":") > 1:
        return host
    return host


def is_loopback_host(raw_host: str) -> bool:
    """Return True only when *raw_host* is a loopback hostname or IP (with optional port)."""
    bare = _extract_host_without_port(raw_host)
    if not bare:
        return False
    if bare in {"localhost", "localhost."}:
        return True
    try:
        return ipaddress.ip_address(bare).is_loopback
    except ValueError:
        return False


def is_loopback_origin(origin: str) -> bool:
    """Return True only for http/https loopback origins (rejects null, file://, foreign hosts)."""
    raw = (origin or "").strip()
    if not raw or raw.lower() == "null":
        return False
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if parsed.username or parsed.password or not parsed.hostname:
        return False
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        return False
    return is_loopback_host(parsed.hostname)


def _header_ci(headers: Mapping[str, str], name: str) -> str:
    """Case-insensitive header lookup supporting both HTTPMessage and plain dicts."""
    val = headers.get(name)
    if val is not None:
        return str(val)
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v)
    return ""


def browser_request_allowed(headers: Mapping[str, str]) -> tuple[bool, str]:
    """Validate Host, Sec-Fetch-Site, and Origin to block browser CSRF & DNS rebinding.

    Non-browser clients (CLI, IDE language server, urllib/httpx) omit Origin/Sec-Fetch-Site
    and send a loopback Host header, so they pass cleanly.
    """
    host = _header_ci(headers, "Host").strip()
    if host and not is_loopback_host(host):
        return False, "invalid_host"

    sec_site = _header_ci(headers, "Sec-Fetch-Site").strip().lower()
    if sec_site and sec_site not in {"none", "same-origin"}:
        return False, "cross_site_blocked"

    origin = _header_ci(headers, "Origin").strip()
    if origin and not is_loopback_origin(origin):
        return False, "invalid_origin"

    return True, ""
