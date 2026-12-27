"""Provider transport: never forward credentials or request bodies via redirects."""
from __future__ import annotations

import ipaddress
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse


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


def open_provider_request(
    request: urllib.request.Request,
    *,
    timeout: float = 180.0,
    proxy_url: str = "",
) -> Any:
    """Use configured proxy/TLS, bypass proxy for loopback, and reject all redirects.

    Blocking even same-origin redirects avoids replaying non-idempotent POSTs and
    keeps the validated destination identical to the credential destination.
    """
    handlers: list[Any] = [_RejectRedirects()]
    clean_proxy = (proxy_url or "").strip()
    if clean_proxy and not _is_loopback_target(request.full_url):
        handlers.append(urllib.request.ProxyHandler({"http": clean_proxy, "https": clean_proxy}))
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)
