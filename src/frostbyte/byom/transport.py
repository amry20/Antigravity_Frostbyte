"""Provider transport: never forward credentials or request bodies via redirects."""
from __future__ import annotations

import urllib.error
import urllib.request
from typing import Any


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Provider redirects are not allowed", headers, fp)


def open_provider_request(request: urllib.request.Request, *, timeout: float = 180.0) -> Any:
    """Use ordinary configured proxies/TLS, but reject all HTTP redirects.

    Blocking even same-origin redirects avoids replaying non-idempotent POSTs and
    keeps the validated destination identical to the credential destination.
    """
    return urllib.request.build_opener(_RejectRedirects()).open(request, timeout=timeout)
