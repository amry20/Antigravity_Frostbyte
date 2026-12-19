"""Gemini Web direct HTTP/GraphQL relay client for FrostByte.

Zero third-party dependencies (uses stdlib + system ``curl`` via ``-K -`` so
cookies and XSRF tokens never appear on process command lines). Completely
isolated from FrostByte's MITM proxy and summarizer pipeline.
"""

from __future__ import annotations

import base64
import codecs
import contextlib
import hashlib
import json
import os
import random
import re
import selectors
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable

from . import web_relay_cards, web_relay_store

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
ORIGIN = "https://gemini.google.com"
DEFAULT_RPC_PREFIX = "/_/BardChatUi"
DEFAULT_BL = "boq_gemini-web-uiserver_20261120.16_p0"
DEFAULT_TIMEZONE = "UTC"
GQL_SUB_SIGNATURE = "2//jkyLeqbh5nmFyM/1TSaWdaQv9jYNtCq858xN60Xi+M="
CLIENT_CAPABILITIES_IDS = [4, 33, 22, 6, 16, 19, 20, 38]

CORE_LOGIN_COOKIES = (
    "__Secure-1PSID",
    "__Secure-3PSID",
    "__Secure-1PSIDTS",
    "__Secure-1PSIDCC",
)
GOOGLE_SESSION_COOKIE_KEYS = (
    "__Secure-1PSID",
    "__Secure-3PSID",
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
    "SAPISID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "OSID",
    "__Secure-OSID",
)

TERMINAL_PHASES = frozenset({
    "COMPLETED",
    "FAILED",
    "STOPPED",
    "HANDED_OFF",
    "REQUIRES_CLIENT_ACTION",
})
XSRF_ERROR_TYPE_URL = "type.googleapis.com/fava.request.XsrfData"

MODE_CATEGORY_SPECS: dict[str, tuple[str, int]] = {
    "auto": ("MODE_CATEGORY_AUTO", 4),
    "fast": ("MODE_CATEGORY_FAST", 1),
    "fast-dynamic": ("MODE_CATEGORY_FAST_DYNAMIC_THINKING", 5),
    "thinking": ("MODE_CATEGORY_THINKING", 2),
    "pro": ("MODE_CATEGORY_PRO", 3),
    "flash-lite": ("MODE_CATEGORY_FLASH_LITE", 6),
    "flash-plus": ("MODE_CATEGORY_FLASH_PLUS", 7),
    "ultra": ("MODE_CATEGORY_ULTRA", 8),
}
MODE_CATEGORY_ENUM_TO_INT: dict[str, int] = {
    "MODE_CATEGORY_UNSPECIFIED": 0,
    **{enum_name: proto_num for enum_name, proto_num in MODE_CATEGORY_SPECS.values()},
}
MODE_CATEGORY_INT_TO_ENUM: dict[int, str] = {
    proto_num: enum_name for enum_name, proto_num in MODE_CATEGORY_ENUM_TO_INT.items()
}
_MODE_CATEGORY_DISPLAY_MAP: dict[str, str] = {
    enum_name: alias for alias, (enum_name, _num) in MODE_CATEGORY_SPECS.items()
}


def normalize_mode_display(raw_model: Any, fallback: str = "") -> str:
    """Normalize internal MODE_CATEGORY_* enums into human-readable model labels."""
    val = str(raw_model or "").strip()
    fb = str(fallback or "").strip()
    if not val:
        return fb
    upper = val.upper()
    if upper in _MODE_CATEGORY_DISPLAY_MAP:
        return _MODE_CATEGORY_DISPLAY_MAP[upper]
    if upper == "MODE_CATEGORY_UNSPECIFIED":
        return fb or "auto"
    if upper.startswith("MODE_CATEGORY_"):
        return upper.removeprefix("MODE_CATEGORY_").lower().replace("_", "-")
    return val

EFFORT_SPECS: dict[str, tuple[str, int]] = {
    "unspecified": ("THINKING_LEVEL_UNSPECIFIED", 0),
    "auto": ("THINKING_LEVEL_UNSPECIFIED", 0),
    "minimal": ("THINKING_LEVEL_MINIMAL", 1),
    "min": ("THINKING_LEVEL_MINIMAL", 1),
    "low": ("THINKING_LEVEL_LOW", 2),
    "standard": ("THINKING_LEVEL_LOW", 2),
    "medium": ("THINKING_LEVEL_MEDIUM", 3),
    "med": ("THINKING_LEVEL_MEDIUM", 3),
    "high": ("THINKING_LEVEL_HIGH", 4),
    "extended": ("THINKING_LEVEL_HIGH", 4),
    "max": ("THINKING_LEVEL_MAX", 5),
    "xhigh": ("THINKING_LEVEL_MAX", 5),
    "deep-think": ("THINKING_LEVEL_MAX", 5),
}
EFFORT_ENUM_TO_INT: dict[str, int] = {
    enum_name: proto_num for enum_name, proto_num in EFFORT_SPECS.values()
}

_XSRF_LOCK = threading.Lock()
_CURL_BIN = shutil.which("curl.exe") or shutil.which("curl") or "curl"
_PS_COOKIE_ADD_RE = re.compile(
    r'System\.Net\.Cookie\(\s*["\']([^"\']+)["\']\s*,\s*["\']([^"\']*)["\']',
    re.I,
)
_CURL_COOKIE_RE = re.compile(
    r"""(?:^|\s)(?:-H|--header)\s+(['"])[Cc]ookie\s*:\s*(.*?)\1|(?:-b|--cookie)\s+(['"])(.*?)\3""",
    re.DOTALL,
)


def _get_origin() -> str:
    override = (os.environ.get("FROSTBYTE_GEMINI_ORIGIN") or os.environ.get("AGX_ORIGIN") or "").strip().rstrip("/")
    return override or ORIGIN


def _get_proxy() -> str:
    return (os.environ.get("FROSTBYTE_GEMINI_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "").strip()


def normalize_rpc_prefix(raw_prefix: str) -> str:
    cleaned = (raw_prefix or "").strip().rstrip("/")
    if not cleaned or not cleaned.startswith("/") or "/_/BardChatUi" not in cleaned:
        return DEFAULT_RPC_PREFIX
    idx = cleaned.index("/_/BardChatUi")
    return f"{cleaned[:idx]}/_/BardChatUi"


def build_agent_page_url(authuser: str = "0", page_path: str = "/agent") -> str:
    base = _get_origin()
    clean_path = "/" + str(page_path or "/agent").strip().lstrip("/")
    if clean_path not in ("/agent", "/app"):
        clean_path = "/agent"
    au = str(authuser or "0").strip()
    if au and au != "0" and au.isdigit():
        return f"{base}/u/{au}{clean_path}"
    return f"{base}{clean_path}"


def build_rpc_endpoints(rpc_prefix: str = DEFAULT_RPC_PREFIX) -> dict[str, str]:
    base = _get_origin()
    pref = normalize_rpc_prefix(rpc_prefix)
    return {
        "xsrf_url": f"{base}{pref}/graphql/xsrfToken",
        "gql_sub_url": f"{base}{pref}/graphql/executeSubscription",
        "stream_generate_url": f"{base}{pref}/data/assistant.lamda.BardFrontendService/StreamGenerate",
        "batchexecute_url": f"{base}{pref}/data/batchexecute",
    }


def _sanitize_cookie_str(raw: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", raw or "").strip()
    cleaned = re.sub(r"^[Cc]ookie\s*:\s*", "", cleaned).strip()
    pairs: list[str] = []
    seen: dict[str, int] = {}
    for chunk in cleaned.split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip()
        val = v.strip()
        if not key or not val or any(ch.isspace() for ch in key):
            continue
        entry = f"{key}={val}"
        if key in seen:
            pairs[seen[key]] = entry
        else:
            seen[key] = len(pairs)
            pairs.append(entry)
    return "; ".join(pairs)


def parse_cookie_input(raw: str) -> str:
    """Parse cookie header, Copy-as-cURL, PowerShell WebRequestSession, or DevTools TSV."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Empty cookie input.")

    # 1. Copy as cURL (-H 'cookie: ...' / -b '...')
    if text.lstrip().lower().startswith("curl "):
        merged: list[str] = []
        for m in _CURL_COOKIE_RE.finditer(text):
            val = m.group(2) if m.group(2) is not None else (m.group(4) or "")
            if val:
                merged.append(val)
        if merged:
            res = _sanitize_cookie_str("; ".join(merged))
            if res:
                return res

    # 2. PowerShell Invoke-WebRequest cookies
    ps_matches = _PS_COOKIE_ADD_RE.findall(text)
    if ps_matches:
        res = _sanitize_cookie_str("; ".join(f"{k}={v}" for k, v in ps_matches))
        if res:
            return res

    # 3. DevTools Application -> Cookies TSV (Name\tValue\tDomain...)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if lines and all("\t" in ln for ln in lines):
        tsv_pairs: list[str] = []
        for ln in lines:
            cols = ln.split("\t")
            if len(cols) >= 2:
                k, v = cols[0].strip(), cols[1].strip()
                if k.rstrip(":").lower() == "cookie" and "=" in v:
                    return _sanitize_cookie_str(v)
                if k and v and "=" not in k:
                    tsv_pairs.append(f"{k}={v}")
        if tsv_pairs:
            res = _sanitize_cookie_str("; ".join(tsv_pairs))
            if res:
                return res

    # 4. Request Headers block (cookie: ... or cookie\n...)
    for idx, ln in enumerate(lines):
        stripped = ln.strip()
        if re.match(r"^cookie\s*:\s*.+", stripped, re.I):
            res = _sanitize_cookie_str(stripped)
            if res:
                return res
        if stripped.rstrip(":").lower() == "cookie" and idx + 1 < len(lines):
            res = _sanitize_cookie_str(lines[idx + 1])
            if res:
                return res

    if re.match(r"^(?:https?://|agx\b|export\s+|source\s+|cd\s+|ls\b|python3?\b)", text, re.I):
        raise ValueError("Input looks like a URL or shell command rather than a Cookie string.")

    joined = " ".join(ln.strip() for ln in lines)
    res = _sanitize_cookie_str(joined)
    if not res:
        raise ValueError("No valid key=value cookie pairs found.")
    return res


def cookie_to_dict(cookie_str: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for chunk in (cookie_str or "").split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip()
        if key:
            out[key] = v.strip()
    return out


def has_google_session_cookie(cookies: dict[str, str]) -> bool:
    return any(bool(cookies.get(k)) for k in GOOGLE_SESSION_COOKIE_KEYS)


def check_cookie_health(cookies: dict[str, str]) -> dict[str, Any]:
    missing_core = [k for k in CORE_LOGIN_COOKIES if not cookies.get(k)]
    has_1p = bool(cookies.get("__Secure-1PSID"))
    has_3p = bool(cookies.get("__Secure-3PSID"))
    has_ts = bool(cookies.get("__Secure-1PSIDTS") or cookies.get("__Secure-3PSIDTS"))
    has_cc = bool(cookies.get("__Secure-1PSIDCC") or cookies.get("__Secure-3PSIDCC"))
    sapisid_src = cookies.get("SAPISID") or cookies.get("__Secure-3PAPISID") or cookies.get("__Secure-1PAPISID") or ""
    return {
        "cookie_count": len(cookies),
        "has_session_cookie": has_google_session_cookie(cookies),
        "has_1psid": has_1p,
        "has_3psid": has_3p,
        "has_psidts": has_ts,
        "has_psidcc": has_cc,
        "has_sapisid": bool(sapisid_src),
        "signing_ok": bool(sapisid_src) and (has_1p or has_3p),
        "missing_core": missing_core,
        "core_ok": has_1p and has_3p and has_ts and has_cc,
    }


def compute_sapisidhash(cookies: dict[str, str], origin: str = "") -> str:
    eff_origin = (origin or _get_origin()).rstrip("/")
    ts = int(time.time())
    parts: list[str] = []
    for key, prefix in (
        ("SAPISID", "SAPISIDHASH"),
        ("__Secure-1PAPISID", "SAPISID1PHASH"),
        ("__Secure-3PAPISID", "SAPISID3PHASH"),
    ):
        val = cookies.get(key)
        if not val and key == "SAPISID":
            val = cookies.get("__Secure-3PAPISID") or cookies.get("__Secure-1PAPISID") or ""
        if val:
            digest = hashlib.sha1(f"{ts} {val} {eff_origin}".encode("utf-8")).hexdigest()
            parts.append(f"{prefix} {ts}_{digest}")
    return " ".join(parts)


def _auth_headers(cookie_str: str, authuser: str = "", origin: str = "") -> list[str]:
    """Google same-origin auth headers for the StreamGenerate/batchexecute XHR.

    The web UI authenticates these calls with an ``Authorization: SAPISIDHASH``
    header derived from the SAPISID cookie (plus ``X-Goog-AuthUser`` for a
    secondary login slot). Sending it makes the relay request look like the
    browser's own XHR instead of an unauthenticated cookie replay.
    """
    out: list[str] = []
    cookies = cookie_to_dict(cookie_str or "")
    if cookies:
        auth = compute_sapisidhash(cookies, origin or _get_origin())
        if auth:
            out.append(f"Authorization: {auth}")
    au = str(authuser or "").strip()
    if au.isdigit() and au != "0":
        out.append(f"X-Goog-AuthUser: {au}")
    return out


def encode_varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | 0x80 if n else byte)
        if not n:
            break
    return bytes(out)


def pv(field_num: int, val: int) -> bytes:
    return encode_varint((field_num << 3) | 0) + encode_varint(val)


def pb(field_num: int, data: bytes) -> bytes:
    return encode_varint((field_num << 3) | 2) + encode_varint(len(data)) + data


def ps(field_num: int, text: str) -> bytes:
    return pb(field_num, text.encode("utf-8"))


def pp(field_num: int, values: list[int]) -> bytes:
    return pb(field_num, b"".join(encode_varint(v) for v in values))


def build_ext_525001261(
    bl: str,
    locale: str = "en-US",
    timezone: str = DEFAULT_TIMEZONE,
    mode_category_num: int = 1,
    thinking_level_num: int = 0,
    mode_id: str = "",
    routing_variant_id: str = "",
) -> str:
    raw = bytearray()
    if mode_id:
        raw += ps(3, mode_id)
    if routing_variant_id:
        raw += ps(6, routing_variant_id)
    raw += ps(8, locale or "en-US")
    raw += pp(9, list(CLIENT_CAPABILITIES_IDS))
    if mode_category_num > 0:
        raw += pv(15, mode_category_num)
    if thinking_level_num > 0:
        raw += pv(16, thinking_level_num)
    raw += ps(17, str(uuid.uuid4()))
    raw += pb(18, ps(1, bl))
    if timezone:
        raw += ps(19, timezone)
    return base64.b64encode(bytes(raw)).decode("ascii")


def _write_temp_secret_bytes(dir_path: Path, filename: str, data: bytes) -> Path:
    fpath = dir_path / filename
    fd = os.open(str(fpath), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return fpath


def _format_curl_config(
    *,
    url: str,
    method: str = "GET",
    headers: list[str] | None = None,
    body_path: str = "",
    timeout: int = 30,
    connect_timeout: int = 15,
    follow_redirects: bool = False,
    max_redirs: int = 5,
    write_out: str = "",
    proxy: str = "",
) -> str:
    def _esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

    lines = [
        "silent",
        "show-error",
        f'url = "{_esc(url)}"',
        f'request = "{_esc(method.upper())}"',
        f'user-agent = "{_esc(USER_AGENT)}"',
        f"connect-timeout = {max(1, int(connect_timeout))}",
        f"max-time = {max(1, int(timeout))}",
    ]
    if proxy:
        lines.append(f'proxy = "{_esc(proxy)}"')
    if follow_redirects:
        lines.append("location")
        lines.append(f"max-redirs = {max(1, int(max_redirs))}")
    for hdr in headers or []:
        if hdr and "\n" not in hdr and "\r" not in hdr:
            lines.append(f'header = "{_esc(hdr)}"')
    if body_path:
        lines.append(f'data-binary = "@{_esc(body_path)}"')
    if write_out:
        lines.append(f'write-out = "{_esc(write_out)}"')
    return "\n".join(lines) + "\n"


def run_curl_request(
    *,
    url: str,
    method: str = "GET",
    headers: list[str] | None = None,
    body: str | bytes | None = None,
    timeout: int = 30,
    follow_redirects: bool = False,
    max_redirs: int = 5,
    with_meta: bool = True,
) -> tuple[str, str, str]:
    """Execute an HTTP request via ``curl -K -``, returning ``(status, effective_url, body)``."""
    status_marker = "__FB_STATUS__:"
    url_marker = "__FB_URL__:"
    write_out = f"{status_marker}%{{http_code}}{url_marker}%{{url_effective}}" if with_meta else ""
    conn_to = min(15, max(1, int(timeout)))

    with tempfile.TemporaryDirectory(prefix="fb_web_") as tmpdir:
        body_path = ""
        if body is not None:
            raw_bytes = body.encode("utf-8") if isinstance(body, str) else body
            body_path = str(_write_temp_secret_bytes(Path(tmpdir), "body.bin", raw_bytes))
        cfg_text = _format_curl_config(
            url=url,
            method=method,
            headers=headers,
            body_path=body_path,
            timeout=timeout,
            connect_timeout=conn_to,
            follow_redirects=follow_redirects,
            max_redirs=max_redirs,
            write_out=write_out,
            proxy=_get_proxy(),
        )
        proc = subprocess.run(
            [_CURL_BIN, "-K", "-"],
            input=cfg_text.encode("utf-8"),
            capture_output=True,
            timeout=max(5, int(timeout) + 5),
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit code {proc.returncode}"
            raise RuntimeError(f"curl request failed ({url}): {err}")

        raw_out = proc.stdout.decode("utf-8", errors="replace")
        if not with_meta:
            return "", url, raw_out
        if status_marker not in raw_out:
            return "", url, raw_out
        body_part, _, meta_part = raw_out.rpartition(status_marker)
        status_code, _, eff_url = meta_part.partition(url_marker)
        return status_code.strip(), eff_url.strip() or url, body_part


def strip_xssi_prefix(text: str) -> str:
    cleaned = (text or "").lstrip()
    if cleaned.startswith(")]}'"):
        nl = cleaned.find("\n")
        return cleaned[nl + 1 :] if nl != -1 else ""
    return text or ""


def parse_wiz_global_data(html: str) -> dict[str, Any]:
    match = re.search(r"window\.WIZ_global_data\s*=\s*", html)
    if not match:
        raise ValueError("window.WIZ_global_data not found in Gemini page HTML.")
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(html, match.end())
    if not isinstance(obj, dict):
        raise ValueError("window.WIZ_global_data is not a JSON object.")
    return obj


def fetch_graphql_xsrf(
    cookie_str: str,
    rpc_prefix: str = DEFAULT_RPC_PREFIX,
    timeout: int = 20,
) -> tuple[str, str]:
    xsrf_url = build_rpc_endpoints(rpc_prefix)["xsrf_url"]
    headers = ["Accept: text/plain"]
    if cookie_str:
        headers.append(f"Cookie: {cookie_str}")
    status, _, body = run_curl_request(
        url=xsrf_url,
        method="GET",
        headers=headers,
        timeout=timeout,
    )
    token = body.strip()
    if status != "200" or not token or token.startswith("<") or "\n" in token or "\r" in token or len(token) > 512:
        raise RuntimeError(f"Invalid GraphQL XSRF response (HTTP {status}).")
    return status, token


def call_batchexecute(
    *,
    rpc_id: str,
    inner_payload: str,
    cookie_str: str,
    bl: str = DEFAULT_BL,
    f_sid: str = "",
    snlm0e: str = "",
    rpc_prefix: str = DEFAULT_RPC_PREFIX,
    source_path: str = "/app",
    authuser: str = "",
    timeout: int = 25,
) -> tuple[str, list[Any]]:
    ep = build_rpc_endpoints(rpc_prefix)["batchexecute_url"]
    params: dict[str, str] = {
        "rpcids": rpc_id,
        "source-path": source_path,
        "bl": bl or DEFAULT_BL,
        "_reqid": str(int(time.time() * 1000) % 1000000),
        "rt": "c",
    }
    if f_sid:
        params["f.sid"] = f_sid
    url = f"{ep}?{urllib.parse.urlencode(params)}"
    f_req = json.dumps([[[rpc_id, inner_payload, None, "generic"]]], separators=(",", ":"))
    form_fields: dict[str, str] = {"f.req": f_req}
    if snlm0e:
        form_fields["at"] = snlm0e
    body = urllib.parse.urlencode(form_fields)

    eff_origin = _get_origin()
    headers = [
        f"Origin: {eff_origin}",
        f"Referer: {eff_origin}/",
        "Content-Type: application/x-www-form-urlencoded;charset=UTF-8",
        "X-Same-Domain: 1",
    ]
    if cookie_str:
        headers.append(f"Cookie: {cookie_str}")
    headers.extend(_auth_headers(cookie_str, authuser))
    status, _, raw_resp = run_curl_request(
        url=url,
        method="POST",
        headers=headers,
        body=body,
        timeout=timeout,
    )
    cleaned = strip_xssi_prefix(raw_resp)
    entries: list[Any] = []
    decoder = json.JSONDecoder()
    for line in cleaned.splitlines():
        s = line.strip()
        if not s or s.isdigit():
            continue
        idx = 0
        while idx < len(s):
            while idx < len(s) and s[idx] in " \t":
                idx += 1
            if idx >= len(s):
                break
            try:
                obj, end_idx = decoder.raw_decode(s, idx)
            except json.JSONDecodeError:
                break
            if isinstance(obj, list):
                for elem in obj:
                    if isinstance(elem, list):
                        entries.append(elem)
            idx = end_idx
    return status, entries


def _looks_like_model_entry(item: Any) -> bool:
    return (
        isinstance(item, list)
        and len(item) >= 2
        and isinstance(item[0], str)
        and bool(item[0].strip())
        and isinstance(item[1], str)
        and bool(item[1].strip())
    )


def _find_model_lists(parsed: Any) -> list[list[Any]]:
    candidates: list[list[Any]] = []
    if not isinstance(parsed, list):
        return candidates
    # Legacy shape: parsed itself or parsed[0] is a flat list of model entries
    if parsed and all(_looks_like_model_entry(x) for x in parsed if isinstance(x, list)):
        if any(_looks_like_model_entry(x) for x in parsed):
            candidates.append(parsed)
    for elem in parsed:
        if isinstance(elem, list) and elem and any(_looks_like_model_entry(x) for x in elem):
            candidates.append(elem)
    return candidates


def _flag_set(flags: Any) -> set[int]:
    out: set[int] = set()
    if isinstance(flags, list):
        for flag in flags:
            if isinstance(flag, bool):
                continue
            if isinstance(flag, int):
                out.add(flag)
            elif isinstance(flag, str) and flag.strip().isdigit():
                out.add(int(flag.strip()))
    return out


def account_model_capacity(tiers: Any, capabilities: Any) -> tuple[int, int]:
    """Return (capacity, capacity_field) using the reference client's ladder."""
    tier_flags = _flag_set(tiers)
    cap_flags = _flag_set(capabilities)
    if 21 in tier_flags:
        return 1, 13
    if 22 in tier_flags:
        return 2, 13
    if 115 in cap_flags:
        return 4, 12
    if 16 in tier_flags or 106 in cap_flags:
        return 3, 12
    if 8 in tier_flags or 19 in cap_flags:
        return 2, 12
    return 1, 12


def _find_models_status(parsed: Any) -> list[Any]:
    """Return the user-status array carrying the model list at index 15."""
    stack: list[Any] = [parsed]
    while stack:
        node = stack.pop()
        if not isinstance(node, list):
            continue
        if (
            len(node) > 15
            and isinstance(node[15], list)
            and any(_looks_like_model_entry(x) for x in node[15])
        ):
            return node
        stack.extend(x for x in node if isinstance(x, list))
    return []


def _parse_models_payload(
    raw_list: Any,
    *,
    capacity: int = 1,
    capacity_field: int = 12,
) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    if not isinstance(raw_list, list):
        return models
    for item in raw_list:
        if not _looks_like_model_entry(item):
            continue
        mid = item[0].strip()
        name = item[1].strip()
        disp = ""
        if len(item) > 19 and isinstance(item[19], str) and item[19].strip():
            disp = item[19].strip()
        elif len(item) > 2 and isinstance(item[2], str) and item[2].strip():
            disp = item[2].strip()
        if len(item) > 11 and isinstance(item[11], str) and item[11].strip():
            desc = item[11].strip()
        elif len(item) > 2 and isinstance(item[2], str):
            desc = item[2].strip()
        else:
            desc = ""

        if len(item) > 17 and isinstance(item[17], int):
            cat_num = item[17]
        elif len(item) > 3 and isinstance(item[3], int):
            cat_num = item[3]
        else:
            cat_num = 0

        # The reference client reads the protocol model number from field 17,
        # falling back to field 9 and then to 1.
        model_number = 1
        for idx in (17, 9):
            if len(item) > idx and isinstance(item[idx], int) and not isinstance(item[idx], bool):
                if item[idx] > 0:
                    model_number = item[idx]
                break

        if name.lower() == "auto":
            cat_enum = "MODE_CATEGORY_AUTO"
            cat_num = MODE_CATEGORY_ENUM_TO_INT.get(cat_enum, 4)
        else:
            cat_enum = MODE_CATEGORY_INT_TO_ENUM.get(cat_num, "")
        label = disp or name or mid
        models.append(
            {
                "id": mid,
                "name": name or label,
                "label": label,
                "description": desc,
                "mode_category_num": cat_num,
                "mode_category": cat_enum,
                "model_number": model_number,
                "capacity": max(1, int(capacity or 1)),
                "capacity_field": 13 if int(capacity_field or 12) == 13 else 12,
                "is_default": name.lower() == "auto",
            }
        )
    return models


def fetch_available_models(
    *,
    cookie_str: str,
    bl: str = DEFAULT_BL,
    f_sid: str = "",
    snlm0e: str = "",
    rpc_prefix: str = DEFAULT_RPC_PREFIX,
    source_path: str = "/app",
    timeout: int = 20,
) -> list[dict[str, Any]]:
    status, entries = call_batchexecute(
        rpc_id="otAQ7b",
        inner_payload="[]",
        cookie_str=cookie_str,
        bl=bl,
        f_sid=f_sid,
        snlm0e=snlm0e,
        rpc_prefix=rpc_prefix,
        source_path=source_path,
        timeout=timeout,
    )
    if status != "200":
        return []
    for entry in entries:
        if len(entry) >= 3 and entry[0] == "wrb.fr" and entry[1] == "otAQ7b" and isinstance(entry[2], str):
            try:
                parsed = json.loads(entry[2])
            except json.JSONDecodeError:
                continue
            for candidate in _find_model_lists(parsed):
                status = _find_models_status(parsed)
                capacity, capacity_field = account_model_capacity(
                    status[16] if len(status) > 16 else None,
                    status[17] if len(status) > 17 else None,
                )
                models = _parse_models_payload(
                    candidate, capacity=capacity, capacity_field=capacity_field
                )
                if models:
                    return models
    return []


def fetch_conversation_turns(
    cid: str,
    state: dict[str, Any],
    cookie_str: str,
    limit: int = 5,
    timeout: int = 20,
) -> list[dict[str, Any]]:
    if not cid or not cookie_str:
        return []
    payload = json.dumps([cid, max(1, int(limit)), None, 1, [0], [4], None, 1], separators=(",", ":"))
    status, entries = call_batchexecute(
        rpc_id="hNvQHb",
        inner_payload=payload,
        cookie_str=cookie_str,
        bl=str(state.get("bl") or DEFAULT_BL),
        f_sid=str(state.get("f_sid") or ""),
        snlm0e=str(state.get("snlm0e") or ""),
        rpc_prefix=normalize_rpc_prefix(str(state.get("rpc_prefix") or DEFAULT_RPC_PREFIX)),
        source_path=f"/app/{cid}",
        timeout=timeout,
    )
    if status != "200":
        return []
    for entry in entries:
        if len(entry) >= 3 and entry[0] == "wrb.fr" and entry[1] == "hNvQHb" and isinstance(entry[2], str):
            try:
                parsed = json.loads(entry[2])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], list):
                return web_relay_cards.parse_hnvqhb_turns(parsed[0], cid=cid)
    return []


def sync_session(
    cookie_str: str | None = None,
    *,
    allow_unauth: bool = False,
    authuser: str = "0",
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    timeout: int = 25,
) -> dict[str, Any]:
    """Fetch Gemini page WIZ_global_data, GraphQL XSRF, and available models, and persist state."""
    eff_acct = (
        web_relay_store.validate_account_id(account_id)
        if account_id
        else web_relay_store.get_active_account_id(base_dir)
    )
    # NOTE: sync_session is the auth-RECOVERY primitive (the sidecar/CDP 401 handlers call it
    # precisely when an account is unhealthy). It must NOT self-gate on account health, or it
    # could never re-harvest a stale session. Health-gating belongs on turn DISPATCH
    # (_stream_gemini_turn_sidecar / provider), which already checks is_account_auth_healthy.
    eff_cookie = (
        cookie_str if cookie_str is not None else web_relay_store.load_cookie(base_dir, account_id=eff_acct)
    ).strip()
    if not eff_cookie and not allow_unauth:
        raise RuntimeError("No Gemini cookie configured. Call fb_web_login with cookie first.")

    cookies = cookie_to_dict(eff_cookie)
    health = check_cookie_health(cookies)
    prev = web_relay_store.load_state(base_dir, account_id=eff_acct)

    html = ""
    eff_url = ""
    status = ""
    req_headers = [f"Cookie: {eff_cookie}"] if eff_cookie else []
    for path in ("/agent", "/app"):
        url = build_agent_page_url(authuser=authuser, page_path=path)
        st, eu, body = run_curl_request(
            url=url,
            method="GET",
            headers=req_headers,
            follow_redirects=True,
            max_redirs=5,
            timeout=timeout,
        )
        if st == "200" and "window.WIZ_global_data" in body:
            status, eff_url, html = st, eu, body
            break
    if not html:
        raise RuntimeError(f"Failed to load Gemini web page (HTTP {status or 'unknown'}). Check cookie or proxy.")

    wiz = parse_wiz_global_data(html)
    logged_in = bool(wiz.get("oPEP7c")) or bool(wiz.get("SNlM0e"))
    if not allow_unauth and not logged_in:
        err_msg = "Gemini session is not logged in (missing SNlM0e / oPEP7c). Refresh your cookie."
        web_relay_store.update_state(
            {
                "logged_in": False,
                "auth_healthy": False,
                "auth_invalid_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "auth_invalid_reason": err_msg,
                "snlm0e": "",
                "graphql_xsrf": "",
                "last_error": err_msg,
            },
            base_dir=base_dir,
            account_id=eff_acct,
        )
        raise RuntimeError(err_msg)

    bl = str(wiz.get("cfb2h") or prev.get("bl") or DEFAULT_BL)
    f_sid = str(wiz.get("FdrFJe") or "")
    snlm0e = str(wiz.get("SNlM0e") or "")
    rpc_prefix = normalize_rpc_prefix(str(wiz.get("eptZe") or wiz.get("Im6cmf") or DEFAULT_RPC_PREFIX))

    _, graphql_xsrf = fetch_graphql_xsrf(cookie_str=eff_cookie, rpc_prefix=rpc_prefix, timeout=20)
    models = fetch_available_models(
        cookie_str=eff_cookie,
        bl=bl,
        f_sid=f_sid,
        snlm0e=snlm0e,
        rpc_prefix=rpc_prefix,
        timeout=20,
    )

    locale_m = re.search(r'<html[^>]*\blang=["\']([A-Za-z0-9_-]{2,16})["\']', html, re.I)
    acct_locale = locale_m.group(1) if locale_m else str(prev.get("account_locale") or "en-US")

    new_state: dict[str, Any] = {
        **prev,
        "origin": _get_origin(),
        "effective_url": eff_url,
        "logged_in": logged_in,
        "auth_healthy": True,
        "auth_invalid_at": "",
        "auth_invalid_reason": "",
        "account_id": eff_acct,
        "authuser": str(authuser or prev.get("authuser") or "0").strip() or "0",
        "account_email": str(wiz.get("oPEP7c") or ""),
        "account_locale": acct_locale,
        "bl": bl,
        "f_sid": f_sid,
        "snlm0e": snlm0e,
        "rpc_prefix": rpc_prefix,
        "graphql_xsrf": graphql_xsrf,
        "available_models": models,
        "cookie_health": health,
        "last_error": "",
        "synced_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    web_relay_store.save_state(new_state, base_dir=base_dir, account_id=eff_acct)
    return new_state


def model_short_aliases(rec: dict[str, Any]) -> list[str]:
    aliases: list[str] = []
    name = str(rec.get("name") or "").strip()
    label = str(rec.get("label") or "").strip()
    cat = str(rec.get("mode_category") or "").strip()
    for candidate in (label, name):
        if candidate:
            hyphen = re.sub(r"[\s_]+", "-", candidate.lower())
            if hyphen and hyphen not in aliases:
                aliases.append(hyphen)
    for alias, (enum_name, _) in MODE_CATEGORY_SPECS.items():
        if enum_name == cat and alias not in aliases:
            aliases.append(alias)
            break
    return aliases


def pick_best_account_model(state: dict[str, Any] | None = None) -> tuple[str, str]:
    st = state if isinstance(state, dict) else {}
    avail = st.get("available_models")
    if not isinstance(avail, list) or not avail:
        return "auto", "auto"
    tier_order = (
        ("MODE_CATEGORY_ULTRA", "ultra", "max"),
        ("MODE_CATEGORY_PRO", "pro", "max"),
        ("MODE_CATEGORY_THINKING", "thinking", "high"),
        ("MODE_CATEGORY_FAST_DYNAMIC_THINKING", "fast-dynamic", "high"),
        ("MODE_CATEGORY_FLASH_PLUS", "flash-plus", "auto"),
        ("MODE_CATEGORY_FAST", "fast", "auto"),
        ("MODE_CATEGORY_FLASH_LITE", "flash-lite", "auto"),
        ("MODE_CATEGORY_AUTO", "auto", "auto"),
    )
    for cat_enum, fallback_alias, rec_effort in tier_order:
        for rec in avail:
            if isinstance(rec, dict) and str(rec.get("mode_category") or "").strip() == cat_enum:
                aliases = model_short_aliases(rec)
                return (aliases[0] if aliases else fallback_alias), rec_effort
    return "auto", "auto"


def resolve_model_spec(
    model_input: str | None,
    mode_id_override: str | None,
    state: dict[str, Any] | None = None,
) -> tuple[str, int, str]:
    st = state if isinstance(state, dict) else {}
    avail = [m for m in (st.get("available_models") or []) if isinstance(m, dict)]
    raw = (model_input or "").strip()
    norm = re.sub(r"[\s_]+", "-", raw.lower())
    override_id = (mode_id_override or "").strip()

    if norm in ("", "auto", "best", "smart"):
        if norm == "best":
            best_alias, _ = pick_best_account_model(st)
            if best_alias and best_alias not in ("best", "smart"):
                return resolve_model_spec(best_alias, override_id, st)
        cat_enum, cat_num = MODE_CATEGORY_SPECS["auto"]
        # Auto still selects a concrete model on the wire: the web client sends
        # the account's "Auto" model id, so a missing header is not equivalent.
        auto_id = override_id
        if not auto_id:
            for rec in avail:
                if rec.get("is_default") or rec.get("mode_category") == cat_enum:
                    auto_id = str(rec.get("id") or "").strip()
                    if auto_id:
                        break
            if not auto_id and avail:
                auto_id = str(avail[0].get("id") or "").strip()
        return cat_enum, cat_num, auto_id

    if norm in ("hydrogen", "hydrogen-low", "4-hydrogen-low"):
        norm = "fast"
    elif norm in ("neon",):
        norm = "pro"

    if norm in MODE_CATEGORY_SPECS:
        cat_enum, cat_num = MODE_CATEGORY_SPECS[norm]
        matched_id = override_id
        if not matched_id:
            for rec in avail:
                if rec.get("mode_category") == cat_enum and rec.get("id"):
                    matched_id = str(rec["id"])
                    break
        if not matched_id:
            # A category without its own registry entry (for example "thinking",
            # which is a level rather than a model) still needs a selector.
            for rec in avail:
                if rec.get("is_default") and rec.get("id"):
                    matched_id = str(rec["id"])
                    break
        return cat_enum, cat_num, matched_id

    for rec in avail:
        rid = str(rec.get("id") or "").strip()
        rname = str(rec.get("name") or "").strip().lower()
        aliases = model_short_aliases(rec)
        if raw == rid or norm == rname or norm in aliases:
            cat_enum = str(rec.get("mode_category") or "MODE_CATEGORY_UNSPECIFIED")
            cat_num = MODE_CATEGORY_ENUM_TO_INT.get(cat_enum, 0)
            return cat_enum, cat_num, override_id or rid

    if re.fullmatch(r"[0-9a-f]{8,32}", raw, re.I):
        return "MODE_CATEGORY_UNSPECIFIED", 0, override_id or raw
    return "MODE_CATEGORY_AUTO", 4, override_id


def resolve_effort_spec(effort_input: str | None) -> tuple[str, int]:
    raw = (effort_input or "").strip()
    if not raw:
        return "THINKING_LEVEL_UNSPECIFIED", 0
    lower_key = re.sub(r"[\s_]+", "-", raw.lower())
    if lower_key in EFFORT_SPECS:
        return EFFORT_SPECS[lower_key]
    raise ValueError(f"Unsupported effort level {raw!r}. Use auto/low/medium/high/max.")


_STREAM_MODEL_NUMBERS: dict[str, int] = {
    "56fdd199312815e2": 1,  # 4 Hydrogen / Flash Plus
    "e6fa609c3fa255c0": 3,  # 4 Neon / Pro Plus
    "8c46e95b1a07cecc": 6,  # Auto / Lite Plus
}


def _resolve_stream_model_number(mode_id: str, mode_category_num: int) -> int:
    mid = str(mode_id or "").strip().lower()
    if mid in _STREAM_MODEL_NUMBERS:
        return _STREAM_MODEL_NUMBERS[mid]
    return max(1, int(mode_category_num or 1))


def _stream_model_route(
    state: dict[str, Any],
    mode_id: str,
    mode_category_num: int,
) -> tuple[int, int, int]:
    """Return (capacity, capacity_field, model_number) for the selected model."""
    mid = str(mode_id or "").strip()
    for rec in state.get("available_models") or []:
        if not isinstance(rec, dict):
            continue
        if mid and str(rec.get("id") or "").strip() == mid:
            try:
                discovered_num = int(rec.get("model_number") or 0)
            except (TypeError, ValueError):
                discovered_num = 0
            return (
                max(1, int(rec.get("capacity") or 1)),
                13 if int(rec.get("capacity_field") or 12) == 13 else 12,
                discovered_num if discovered_num > 0 else _resolve_stream_model_number(mid, mode_category_num),
            )
    # No registry entry: keep the historically working selector (capacity 4,
    # field 12) and the protocol model-number table.
    return 4, 12, _resolve_stream_model_number(mid, mode_category_num)


def _relay_protocol() -> str:
    raw = (os.environ.get("FROSTBYTE_RELAY_PROTOCOL") or "stream_generate").strip().lower()
    return "gql" if raw in ("gql", "graphql") else "stream_generate"


def _relay_max_attempts() -> int:
    try:
        value = int(os.environ.get("FROSTBYTE_WEB_MAX_RETRIES", "3") or 3)
    except ValueError:
        value = 3
    return max(1, min(6, value))


def _relay_gap_ms() -> tuple[int, int]:
    """Random pacing window between inference requests, in milliseconds."""
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("FROSTBYTE_RELAY_PACING_IN_TESTS"):
        return 0, 0
    try:
        low = int(os.environ.get("FROSTBYTE_RELAY_MIN_GAP_MS", "1500") or 0)
        high = int(os.environ.get("FROSTBYTE_RELAY_MAX_GAP_MS", "4000") or 0)
    except ValueError:
        return 1500, 4000
    low = max(0, low)
    high = max(low, high)
    return low, high


def _relay_pacing_wait(
    *,
    account_id: str,
    base_dir: Path | str | None,
    cancel_event: threading.Event | None = None,
) -> None:
    """Wait the randomized gap the web UI leaves between two prompts."""
    low, high = _relay_gap_ms()
    if high <= 0:
        return
    last = 0.0
    try:
        state = web_relay_store.load_state(base_dir, account_id=account_id)
        last = float(state.get("last_inference_end_epoch") or 0.0)
    except Exception:
        last = 0.0
    gap_sec = random.uniform(float(low), float(high)) / 1000.0
    remaining = gap_sec - (time.time() - last) if last > 0 else gap_sec
    if remaining <= 0:
        return
    remaining = min(remaining, 30.0)
    if cancel_event is not None:
        cancel_event.wait(remaining)
    else:
        time.sleep(remaining)


def _relay_note_request_end(*, account_id: str, base_dir: Path | str | None) -> None:
    try:
        web_relay_store.update_state(
            {"last_inference_end_epoch": time.time()},
            base_dir=base_dir,
            account_id=account_id,
        )
    except Exception:
        pass


def stream_thinking_flag(effort: str | None) -> int:
    """Map a FrostByte effort name to the web client's thinking header value.

    The web UI sends 1 for low, 4 for medium and 2 for high (see the reference
    client's ParseThinkingLevel); the GraphQL enum numbering is unrelated.
    """
    key = re.sub(r"[\s_]+", "-", str(effort or "").strip().lower())
    if key in ("medium", "med"):
        return 4
    if key in ("high", "extended", "max", "xhigh", "deep-think"):
        return 2
    return 1


def build_stream_model_header(
    *,
    model_id: str,
    mode_category_num: int = 1,
    thinking_level_num: int = 0,
    session_id: str = "",
    capacity_tail: int = 4,
    capacity_field: int = 12,
    model_number: int | None = None,
    thinking_flag: int | None = None,
) -> str:
    """Build the JSPB model selector used by StreamGenerate (modern Gemini Web shape).

    Layout mirrors the reference client: the account capacity sits at field
    ``capacity_field`` (12 or 13, which makes the header 17 or 18 slots), the
    protocol model number follows at ``14+offset``, then the thinking flag and
    the stable per-client generation id.
    """
    offset = 1 if int(capacity_field or 12) == 13 else 0
    number = int(model_number) if model_number is not None else _resolve_stream_model_number(
        model_id, mode_category_num
    )
    flag = int(thinking_flag) if thinking_flag is not None else (2 if int(thinking_level_num or 0) >= 4 else 1)
    header: list[Any] = [None] * (17 + offset)
    header[0] = 1
    header[4] = str(model_id or "")
    header[7] = 0
    header[8] = [4, 5, 6, 8]
    header[int(capacity_field or 12) - 1] = max(1, int(capacity_tail or 1))
    header[14 + offset] = max(1, number)
    header[15 + offset] = flag
    header[16 + offset] = str(session_id or uuid.uuid4()).upper()
    return json.dumps(header, separators=(",", ":"))


def build_graphql_payloads(
    *,
    prompt: str,
    turn_id: str,
    state: dict[str, Any],
    model: str | None = None,
    mode_id: str | None = None,
    effort: str | None = None,
    conversation_id: str = "",
    parent_request_id: str = "",
    parent_response_id: str = "",
    dm: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    mode_cat_enum, mode_cat_num, resolved_mode_id = resolve_model_spec(model, mode_id, state)
    eff_effort = (effort or "auto").strip()
    if eff_effort.lower() in ("auto-best", "best"):
        _, eff_effort = pick_best_account_model(state)
    thinking_enum, thinking_num = resolve_effort_spec(eff_effort)

    identifiers: dict[str, Any] = {}
    if conversation_id:
        identifiers["conversationId"] = conversation_id
    if parent_request_id:
        identifiers["parentRequestId"] = parent_request_id
    if parent_response_id:
        identifiers["parentResponseId"] = parent_response_id

    req_obj: dict[str, Any] = {
        "query": {"text": prompt, "isZeroStatePrompt": False},
        "enableTokenStreaming": True,
        "disableQuiz": False,
        "clientCapabilities": ["AST", "MULTI_MODE_PICKER"],
        "isAgentChat": True,
        "clientTurnId": turn_id,
        "identifiers": identifiers,
        "userSelectedFeatureMode": "FEATURE_MODE_AGENT",
    }
    if resolved_mode_id:
        req_obj["requestedModeId"] = resolved_mode_id
    if mode_cat_enum and mode_cat_enum != "MODE_CATEGORY_UNSPECIFIED":
        req_obj["requestedModeCategory"] = mode_cat_enum
    if thinking_enum and thinking_enum != "THINKING_LEVEL_UNSPECIFIED":
        req_obj["requestedThinkingLevel"] = thinking_enum
    if dm:
        req_obj["isAgentDirectMessage"] = True

    variables = {
        "input": {"request": req_obj, "clientTurnId": turn_id},
        "turnConnections": [],
        "sidebarConnections": [],
        "isAgentDirectMessage": bool(dm),
    }
    meta = {
        "mode_cat_enum": mode_cat_enum,
        "mode_cat_num": mode_cat_num,
        "mode_id": resolved_mode_id,
        "effort_input": eff_effort,
        "thinking_enum": thinking_enum,
        "thinking_num": thinking_num,
    }
    return req_obj, variables, meta


class GraphQLArrayStreamParser:
    """Incremental parser for chunked JSON arrays or objects."""

    def __init__(self) -> None:
        self._buf = ""
        self._started = False
        self._decoder = json.JSONDecoder()

    def push(self, chunk: str) -> list[dict[str, Any]]:
        if chunk:
            self._buf += chunk
        items: list[dict[str, Any]] = []
        while True:
            self._buf = self._buf.lstrip(" \t\r\n")
            if not self._started:
                if self._buf.startswith(")]}'"):
                    nl = self._buf.find("\n")
                    if nl == -1:
                        break
                    self._buf = self._buf[nl + 1 :].lstrip(" \t\r\n")
                if self._buf.startswith("["):
                    self._buf = self._buf[1:]
                    self._started = True
                elif self._buf.startswith("{"):
                    self._started = True
                else:
                    break

            self._buf = self._buf.lstrip(" \t\r\n,")
            if not self._buf or self._buf.startswith("]"):
                if self._buf.startswith("]"):
                    self._buf = self._buf[1:]
                    self._started = False
                break
            try:
                obj, end_idx = self._decoder.raw_decode(self._buf)
            except json.JSONDecodeError:
                break
            self._buf = self._buf[end_idx:]
            if isinstance(obj, dict):
                items.append(obj)
            elif isinstance(obj, list):
                items.extend(x for x in obj if isinstance(x, dict))
        return items


def _extract_ast_text(node: Any, parts: list[str]) -> None:
    skip_keys = {
        "__typename",
        "id",
        "responseId",
        "requestId",
        "conversationId",
        "thinkingState",
        "thoughtSteps",
        "thoughtBlocks",
        "thoughts",
        "structuredThought",
        "structuredThoughtSteps",
        "remyModelThoughtSummary",
        "modelThoughtSummary",
    }
    if isinstance(node, str):
        if node.strip():
            parts.append(node)
        return
    if isinstance(node, list):
        for elem in node:
            _extract_ast_text(elem, parts)
        return
    if isinstance(node, dict):
        for direct_key in ("markdownResponse", "markdown", "displayText", "code", "text"):
            val = node.get(direct_key)
            if isinstance(val, str) and val:
                parts.append(val)
                return
        for k, v in node.items():
            if k in skip_keys:
                continue
            if isinstance(v, (dict, list)):
                _extract_ast_text(v, parts)


def _extract_thought_texts(node: Any, out: list[str]) -> None:
    if isinstance(node, str):
        s = node.strip()
        if s and s not in out:
            out.append(s)
        return
    if isinstance(node, list):
        for item in node:
            _extract_thought_texts(item, out)
        return
    if isinstance(node, dict):
        for key in ("thoughtHeader", "thoughtToolHeader", "toolThoughtHeader", "header", "title", "text", "summary"):
            val = node.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in out:
                out.append(val.strip())
            elif isinstance(val, (dict, list)):
                _extract_thought_texts(val, out)
        for k, v in node.items():
            if k in ("__typename", "id"):
                continue
            if isinstance(v, (dict, list)):
                _extract_thought_texts(v, out)


def _extract_status_texts(node: Any, out: list[str]) -> None:
    if isinstance(node, list):
        for item in node:
            _extract_status_texts(item, out)
        return
    if isinstance(node, dict):
        for key in ("displayMessage", "statusMessage", "toolName", "message", "text", "title", "label"):
            val = node.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in out:
                out.append(val.strip())
        for k, v in node.items():
            if k not in ("__typename", "id", "emoji", "remyModelThoughtSummary", "modelThoughtSummary"):
                if isinstance(v, (dict, list)):
                    _extract_status_texts(v, out)


def extract_frame_snapshot(item: dict[str, Any]) -> dict[str, Any]:
    snap: dict[str, Any] = {
        "conversationId": "",
        "requestId": "",
        "responseId": "",
        "phase": "",
        "thoughts": [],
        "status_updates": [],
        "text": "",
        "errors": [],
        "modelAttributionName": "",
        "resolvedModeCategory": "",
    }
    if isinstance(item.get("errors"), list):
        snap["errors"].extend(e for e in item["errors"] if isinstance(e, dict))
    if isinstance(item.get("error"), dict):
        snap["errors"].append(item["error"])

    data = item.get("data")
    if not isinstance(data, dict):
        return snap
    gen = data.get("generate")
    if not isinstance(gen, dict):
        return snap

    if isinstance(gen.get("phase"), str):
        snap["phase"] = gen["phase"]
    if isinstance(gen.get("error"), dict):
        snap["errors"].append(gen["error"])
    if isinstance(gen.get("conversationId"), str):
        snap["conversationId"] = gen["conversationId"]
    if isinstance(gen.get("requestId"), str):
        snap["requestId"] = gen["requestId"]

    conv = gen.get("conversation")
    if isinstance(conv, dict):
        cid = conv.get("conversationId") or conv.get("id")
        if isinstance(cid, str) and cid and not snap["conversationId"]:
            snap["conversationId"] = cid

    turn = gen.get("turn")
    if not isinstance(turn, dict):
        return snap

    cti = turn.get("currentTurnIdentifiers")
    if isinstance(cti, dict):
        snap["conversationId"] = str(cti.get("conversationId") or snap["conversationId"])
        snap["requestId"] = str(cti.get("requestId") or snap["requestId"])
        snap["responseId"] = str(cti.get("responseId") or snap["responseId"])

    for key, snap_key in (("conversationId", "conversationId"), ("requestId", "requestId"), ("responseId", "responseId")):
        if isinstance(turn.get(key), str) and turn[key] and not snap[snap_key]:
            snap[snap_key] = turn[key]

    resp = turn.get("response") if isinstance(turn.get("response"), dict) else turn
    if not isinstance(resp, dict):
        return snap

    selected_id = resp.get("selectedResponseId")
    if isinstance(selected_id, str) and selected_id:
        snap["responseId"] = selected_id
    elif isinstance(resp.get("responseId"), str) and resp["responseId"] and not snap["responseId"]:
        snap["responseId"] = resp["responseId"]

    if isinstance(resp.get("modelAttributionName"), str):
        snap["modelAttributionName"] = resp["modelAttributionName"].strip()
    if isinstance(resp.get("resolvedModeCategory"), str):
        snap["resolvedModeCategory"] = resp["resolvedModeCategory"].strip()

    mr_list = resp.get("modelResponses")
    chosen: dict[str, Any] | None = None
    if isinstance(mr_list, list) and mr_list:
        for mr in mr_list:
            if isinstance(mr, dict) and selected_id and mr.get("responseId") == selected_id:
                chosen = mr
                break
        if chosen is None:
            chosen = next((mr for mr in mr_list if isinstance(mr, dict)), None)

    if chosen is not None:
        if isinstance(chosen.get("responseId"), str) and chosen["responseId"] and not snap["responseId"]:
            snap["responseId"] = chosen["responseId"]
        if isinstance(chosen.get("modelAttributionName"), str) and chosen["modelAttributionName"].strip():
            snap["modelAttributionName"] = chosen["modelAttributionName"].strip()

        md_resp = chosen.get("markdownResponse")
        if isinstance(md_resp, str) and md_resp:
            snap["text"] = md_resp
        else:
            spr = chosen.get("structuredPrettyResponse")
            if isinstance(spr, dict) and spr.get("constrainedChildren"):
                parts: list[str] = []
                _extract_ast_text(spr["constrainedChildren"], parts)
                snap["text"] = "".join(parts)

        for tkey in ("thinkingState", "thoughtSteps", "thoughtBlocks", "thoughts", "structuredThought", "structuredThoughtSteps"):
            if chosen.get(tkey) is not None:
                _extract_thought_texts(chosen[tkey], snap["thoughts"])

    for skey in ("statusUpdates", "remyStatusUpdates", "toolStatusUpdates"):
        if turn.get(skey) is not None:
            _extract_status_texts(turn[skey], snap["status_updates"])
    return snap


def format_error_code(err: dict[str, Any]) -> str:
    code = err.get("code")
    if code is None and isinstance(err.get("details"), list):
        for d in err["details"]:
            if isinstance(d, dict) and isinstance(d.get("metadata"), dict) and d["metadata"].get("error_code"):
                code = d["metadata"]["error_code"]
                break
    if isinstance(code, float) and code.is_integer():
        return str(int(code))
    return str(code or "")


def error_hint_for_code(code_str: str) -> str:
    if code_str in ("1061", "7", "16", "401", "403", "UNAUTHENTICATED", "PERMISSION_DENIED"):
        return "Authentication error or expired cookie. Re-run fb_web_login with a fresh cookie."
    return ""


def summarize_graphql_items(items: list[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "conversationId": "",
        "requestId": "",
        "responseId": "",
        "phases": [],
        "thoughts": [],
        "status_updates": [],
        "text": "",
        "display_text": "",
        "interactive_prompts": [],
        "errors": [],
        "modelAttributionName": "",
        "resolvedModeCategory": "",
    }
    for item in items:
        snap = extract_frame_snapshot(item)
        for k in ("conversationId", "requestId", "responseId", "modelAttributionName", "resolvedModeCategory"):
            if snap[k]:
                summary[k] = snap[k]
        if snap["phase"] and (not summary["phases"] or summary["phases"][-1] != snap["phase"]):
            summary["phases"].append(snap["phase"])
        for t in snap["thoughts"]:
            if t not in summary["thoughts"]:
                summary["thoughts"].append(t)
        for s in snap["status_updates"]:
            if s not in summary["status_updates"]:
                summary["status_updates"].append(s)
        if snap["text"] and len(snap["text"]) > len(summary["text"]):
            # Frames carry cumulative candidate snapshots; the longest one is the
            # most complete answer (a trailing short status frame must not win).
            summary["text"] = snap["text"]
        for err in snap["errors"]:
            if err not in summary["errors"]:
                summary["errors"].append(err)
    return summary


def _is_xsrf_400_frame(item: dict[str, Any]) -> bool:
    err = item.get("error")
    if not isinstance(err, dict):
        return False
    details = err.get("details")
    if isinstance(details, list):
        for detail in details:
            if isinstance(detail, dict) and detail.get("@type") == XSRF_ERROR_TYPE_URL:
                return True
    msg = str(err.get("message") or "")
    return bool(re.search(r"XsrfException|XSRF token", msg, re.I))


def _is_xsrf_400_error(http_status: str, body_text: str) -> bool:
    if http_status == "400" and re.search(r"XsrfException|XSRF token", body_text or "", re.I):
        return True
    for item in decode_json_stream_items(body_text):
        if _is_xsrf_400_frame(item):
            return True
    return False


def decode_json_stream_items(raw_text: str) -> list[dict[str, Any]]:
    parser = GraphQLArrayStreamParser()
    items = parser.push(raw_text)
    if items:
        return items
    text = strip_xssi_prefix(raw_text).strip()
    if not text:
        return []
    decoder = json.JSONDecoder()
    out: list[dict[str, Any]] = []
    idx = 0
    while idx < len(text):
        while idx < len(text) and text[idx] in " \t\r\n,[":
            idx += 1
        if idx >= len(text) or text[idx] == "]":
            break
        try:
            obj, end_idx = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            break
        idx = end_idx
        if isinstance(obj, dict):
            out.append(obj)
        elif isinstance(obj, list):
            out.extend(x for x in obj if isinstance(x, dict))
    return out


class _Win32PipeSelector:
    """Windows pipe readiness polling via PeekNamedPipe (avoids WSAENOTSOCK on pipes)."""

    def __init__(self, fd: int) -> None:
        import ctypes
        import msvcrt

        self._ctypes = ctypes
        self._handle = msvcrt.get_osfhandle(fd)
        self._peek = ctypes.windll.kernel32.PeekNamedPipe

    def select(self, timeout: float | None = None) -> list[bool]:
        budget = 0.0 if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + budget
        avail = self._ctypes.c_uint32(0)
        while True:
            ok = self._peek(self._handle, None, 0, None, self._ctypes.byref(avail), None)
            if not ok or avail.value > 0:
                return [True]
            if timeout is not None and time.monotonic() >= deadline:
                return []
            time.sleep(0.02)

    def close(self) -> None:
        pass


def _pipe_selector(fd: int) -> Any:
    if sys.platform == "win32":
        return _Win32PipeSelector(fd)
    sel = selectors.DefaultSelector()
    sel.register(fd, selectors.EVENT_READ)
    return sel


def _extract_sg_thoughts(node: Any, out: list[str] | None = None) -> list[str]:
    if out is None:
        out = []
    if isinstance(node, str):
        s = node.strip()
        if s and s not in out:
            out.append(s)
    elif isinstance(node, list):
        # Each thought entry in cand[37] typically holds [full_markdown, [header, body], ...];
        # prefer the leading combined string when present to avoid duplicate splits.
        if node and isinstance(node[0], str) and node[0].strip():
            s = node[0].strip()
            if s not in out:
                out.append(s)
        else:
            for child in node:
                _extract_sg_thoughts(child, out)
    return out


class StreamGenerateStreamParser:
    """Incremental parser for BardFrontendService/StreamGenerate (rt=c) responses."""

    def __init__(self, marker: str = "__FB_HTTP_STATUS__:") -> None:
        self._buf = ""
        self._stripped_xssi = False
        self._marker = marker
        self._last_cid = ""
        self._last_rid = ""
        self._seen_content = False

    def _parse_line(self, raw_line: str) -> list[dict[str, Any]]:
        s = raw_line.strip()
        if self._marker in s:
            s = s.split(self._marker, 1)[0].strip()
        if not s or s.isdigit():
            return []
        try:
            arr = json.loads(s)
        except json.JSONDecodeError:
            return []
        if not isinstance(arr, list):
            return []

        items: list[dict[str, Any]] = []
        for entry in arr:
            if not isinstance(entry, list) or not entry:
                continue
            tag = entry[0]
            if tag == "wrb.fr":
                if len(entry) >= 6 and entry[5]:
                    err_raw = entry[5]
                    err_code = err_raw[0] if isinstance(err_raw, list) and err_raw else err_raw
                    err_msg = (
                        f"StreamGenerate RPC error {format_error_code({'code': err_code})}"
                        if isinstance(err_code, int)
                        else f"StreamGenerate RPC error: {err_raw}"
                    )
                    items.append({"error": {"code": err_code, "message": err_msg}})
                if len(entry) >= 3 and isinstance(entry[2], str) and entry[2].strip():
                    try:
                        payload = json.loads(entry[2])
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(payload, list):
                        continue
                    ids = payload[1] if len(payload) > 1 and isinstance(payload[1], list) else []
                    cid = str(ids[0]) if len(ids) > 0 and isinstance(ids[0], str) else ""
                    rid = str(ids[1]) if len(ids) > 1 and isinstance(ids[1], str) else ""
                    if cid:
                        self._last_cid = cid
                    if rid:
                        self._last_rid = rid

                    cands = payload[4] if len(payload) > 4 and isinstance(payload[4], list) else []
                    cand = cands[0] if cands and isinstance(cands[0], list) else []
                    rcid = str(cand[0]) if cand and isinstance(cand[0], str) else ""
                    text = ""
                    if len(cand) > 1 and isinstance(cand[1], list) and cand[1]:
                        parts = [p for p in cand[1] if isinstance(p, str)]
                        text = "\n".join(parts)
                    thoughts: list[str] = []
                    if len(cand) > 37 and isinstance(cand[37], list):
                        thoughts = _extract_sg_thoughts(cand[37])

                    model_responses: list[dict[str, Any]] = []
                    if rcid or text or thoughts:
                        self._seen_content = True
                        model_responses.append(
                            {
                                "responseId": rcid,
                                "markdownResponse": text,
                                "thinkingState": [{"thoughtHeader": t} for t in thoughts],
                            }
                        )
                    if cid or rid or model_responses:
                        items.append(
                            {
                                "data": {
                                    "generate": {
                                        "phase": "STREAMING",
                                        "conversationId": cid or self._last_cid,
                                        "requestId": rid or self._last_rid,
                                        "turn": {
                                            "response": {
                                                "selectedResponseId": rcid,
                                                "modelResponses": model_responses,
                                            }
                                        },
                                    }
                                }
                            }
                        )
            elif tag == "e" and self._seen_content:
                items.append(
                    {
                        "data": {
                            "generate": {
                                "phase": "COMPLETED",
                                "conversationId": self._last_cid,
                                "requestId": self._last_rid,
                            }
                        }
                    }
                )
        return items

    def push(self, chunk: str) -> list[dict[str, Any]]:
        if chunk:
            self._buf += chunk
        if not self._stripped_xssi:
            stripped = self._buf.lstrip(" \t\r\n")
            if stripped.startswith(")]}'"):
                nl = stripped.find("\n")
                if nl == -1:
                    return []
                self._buf = stripped[nl + 1 :]
                self._stripped_xssi = True
            elif len(stripped) > 4 or "\n" in self._buf:
                self._stripped_xssi = True
        items: list[dict[str, Any]] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            items.extend(self._parse_line(line))
        return items

    def finish(self) -> list[dict[str, Any]]:
        if not self._buf:
            return []
        rem = self._buf
        self._buf = ""
        return self._parse_line(rem)


def decode_stream_generate_items(raw_text: str) -> list[dict[str, Any]]:
    parser = StreamGenerateStreamParser()
    items = parser.push(raw_text)
    items.extend(parser.finish())
    return items


_TRANSIENT_DISCONNECT_RE = re.compile(
    r"(empty reply|closed connection|server closed|connection reset|reset by peer|"
    r"connection was aborted|broken pipe|recv failure|unexpected eof|"
    r"transfer closed|partial file|ssl_read|http/2 stream|curl:\s*\((?:18|35|52|55|56|92)\))",
    re.I,
)


def _is_pre_first_byte_disconnect(
    *,
    http_status: str,
    body_text: str,
    items: list[dict[str, Any]],
    timed_out: bool,
    cancelled: bool,
    stderr_text: str,
) -> bool:
    if cancelled or timed_out or items:
        return False
    st = str(http_status or "").strip()
    if st not in ("", "0", "000"):
        return False
    err = str(stderr_text or "").strip()
    if (body_text or "").strip():
        return bool(err and _TRANSIENT_DISCONNECT_RE.search(err))
    if st in ("0", "000") and not err:
        return True
    return bool(err and _TRANSIENT_DISCONNECT_RE.search(err))


_STREAM_MAX_TOTAL_LOCAL = threading.local()


def _run_stream_with_disconnect_retry(
    stream_fn: Callable[..., tuple[str, str, list[dict[str, Any]], bool, str, bool]],
    *,
    url: str,
    headers: list[str],
    body: str,
    timeout_fn: Callable[[], int],
    rem_fn: Callable[[int], int],
    on_frame: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    max_retries: int = 2,
    idle_cap: int | None = 120,
) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
    attempt = 0
    while True:
        rem_total = max(1, int(timeout_fn()))
        eff_idle = min(rem_total, int(idle_cap)) if (idle_cap is not None and idle_cap > 0) else rem_total
        prev_max_total = getattr(_STREAM_MAX_TOTAL_LOCAL, "max_total_timeout", None)
        _STREAM_MAX_TOTAL_LOCAL.max_total_timeout = max(30, rem_total + 15)
        try:
            res = stream_fn(
                url=url,
                headers=headers,
                body=body,
                timeout=eff_idle,
                on_frame=on_frame,
                cancel_event=cancel_event,
            )
        finally:
            _STREAM_MAX_TOTAL_LOCAL.max_total_timeout = prev_max_total
        http_status, body_text, items, timed_out, stderr_text, cancelled = res
        if cancel_event is not None and cancel_event.is_set():
            return res
        if attempt >= max_retries or rem_fn(0) < 8:
            return res
        if not _is_pre_first_byte_disconnect(
            http_status=http_status,
            body_text=body_text,
            items=items,
            timed_out=timed_out,
            cancelled=cancelled,
            stderr_text=stderr_text,
        ):
            return res
        delay = min(2.0, 0.35 * (2 ** attempt), max(0.0, float(rem_fn(0)) - 5.0))
        attempt += 1
        if delay > 0:
            if cancel_event is not None:
                if cancel_event.wait(delay):
                    return res
            else:
                time.sleep(delay)


def _stream_http_raw_impl(
    *,
    url: str,
    headers: list[str],
    body: str,
    timeout: int,
    on_frame: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    parser: Any | None = None,
    max_total_timeout: int | None = None,
) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
    marker = "__FB_HTTP_STATUS__:"
    idle_timeout = max(1, int(timeout or 180))
    if max_total_timeout is None:
        local_cap = getattr(_STREAM_MAX_TOTAL_LOCAL, "max_total_timeout", None)
        if local_cap is not None:
            max_total_timeout = max(int(idle_timeout) + 15, int(local_cap))
    eff_max_total = (
        max(15, int(max_total_timeout))
        if max_total_timeout is not None
        else max(30, int(idle_timeout) * 2 + 60, int(idle_timeout) + 180)
    )
    conn_to = min(15, idle_timeout)
    stream_parser = parser if parser is not None else GraphQLArrayStreamParser()

    with tempfile.TemporaryDirectory(prefix="fb_stream_") as tmpdir:
        body_path = str(_write_temp_secret_bytes(Path(tmpdir), "body.json", body.encode("utf-8")))
        cfg_text = _format_curl_config(
            url=url,
            method="POST",
            headers=headers,
            body_path=body_path,
            timeout=eff_max_total,
            connect_timeout=conn_to,
            write_out=f"{marker}%{{http_code}}",
            proxy=_get_proxy(),
        )
        proc = subprocess.Popen(
            [_CURL_BIN, "-N", "-K", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(cfg_text.encode("utf-8"))
        proc.stdin.close()

        stdout_fd = proc.stdout.fileno()
        sel = _pipe_selector(stdout_fd)
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        raw_chunks: list[str] = []
        items: list[dict[str, Any]] = []
        last_activity = time.monotonic()
        timed_out = False
        cancelled = False

        def _consume_bytes(chunk_bytes: bytes) -> None:
            nonlocal last_activity
            last_activity = time.monotonic()
            text_chunk = decoder.decode(chunk_bytes, final=False)
            raw_chunks.append(text_chunk)
            for it in stream_parser.push(text_chunk):
                items.append(it)
                if on_frame is not None and not _is_xsrf_400_frame(it):
                    on_frame(extract_frame_snapshot(it), it)

        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                remaining = idle_timeout - (time.monotonic() - last_activity)
                if remaining <= 0:
                    timed_out = True
                    break
                events = sel.select(timeout=min(0.25, remaining))
                if not events:
                    if proc.poll() is not None:
                        while sel.select(timeout=0.0):
                            chunk_bytes = os.read(stdout_fd, 4096)
                            if not chunk_bytes:
                                break
                            _consume_bytes(chunk_bytes)
                        break
                    continue
                chunk_bytes = os.read(stdout_fd, 4096)
                if not chunk_bytes:
                    break
                _consume_bytes(chunk_bytes)
            tail = decoder.decode(b"", final=True)
            if tail:
                raw_chunks.append(tail)
                for it in stream_parser.push(tail):
                    items.append(it)
                    if on_frame is not None and not _is_xsrf_400_frame(it):
                        on_frame(extract_frame_snapshot(it), it)
            if hasattr(stream_parser, "finish"):
                for it in stream_parser.finish():
                    items.append(it)
                    if on_frame is not None and not _is_xsrf_400_frame(it):
                        on_frame(extract_frame_snapshot(it), it)
        finally:
            sel.close()
            if timed_out or cancelled:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)

        stderr_text = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else ""
        if not cancelled and (proc.returncode == 28 or "operation timed out" in stderr_text.lower()):
            timed_out = True

    full_raw = "".join(raw_chunks)
    http_status = ""
    body_text = full_raw
    if marker in full_raw:
        body_text, _, http_status = full_raw.rpartition(marker)
        http_status = http_status.strip()
    return http_status, body_text, items, timed_out, stderr_text, cancelled


def _stream_http_raw_callback(
    *,
    url: str,
    headers: list[str],
    body: str,
    timeout: int,
    on_frame: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
    return _stream_http_raw_impl(
        url=url,
        headers=headers,
        body=body,
        timeout=timeout,
        on_frame=on_frame,
        cancel_event=cancel_event,
        parser=GraphQLArrayStreamParser(),
    )


def _try_cdp_page_transport(
    *,
    url: str,
    headers: list[str],
    body: str,
    timeout: int,
    on_frame: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, str, list[dict[str, Any]], bool, str, bool] | None:
    """Browser-context transport (u22 root fix): run the batchexecute POST via
    fetch() inside the logged-in relay page, so Google sees the same client
    fingerprint as manual chat. Returns None when unavailable -> caller falls
    back to plain HTTP. Mode: FROSTBYTE_RELAY_TRANSPORT = auto|cdp|http."""
    mode = (os.environ.get("FROSTBYTE_RELAY_TRANSPORT") or "auto").strip().lower()
    if mode == "http":
        return None
    if os.environ.get("PYTEST_CURRENT_TEST") and mode != "cdp":
        return None
    try:
        from . import web_relay_cdp as cdp

        port = cdp.get_active_cdp_port()
        if not port:
            if mode != "cdp":
                return None
            port = cdp.launch_relay_browser_keepalive(wait_sec=20)
            if not port:
                return None
        ws = cdp.ensure_gemini_page(port)
        if not ws:
            return None
        hdr: dict[str, str] = {}
        for h in headers or []:
            if isinstance(h, str) and ":" in h:
                k, _, v = h.partition(":")
                hdr[k.strip()] = v.strip()
        res = cdp.page_fetch(ws, url, hdr, body, timeout=float(max(15, int(timeout))) + 15.0)
        if res is None:
            return None
        status, text = res
        parser = StreamGenerateStreamParser()
        items: list[dict[str, Any]] = []
        for it in parser.push(text):
            items.append(it)
            if on_frame is not None and not _is_xsrf_400_frame(it):
                try:
                    on_frame(extract_frame_snapshot(it), it)
                except Exception:
                    pass
        if status == 200 and not text:
            return None
        return (str(status), text, items, False, "", bool(cancel_event is not None and cancel_event.is_set()))
    except Exception:
        return None


def _stream_generate_http_callback(
    *,
    url: str,
    headers: list[str],
    body: str,
    timeout: int,
    on_frame: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, str, list[dict[str, Any]], bool, str, bool]:
    cdp_res = _try_cdp_page_transport(
        url=url,
        headers=headers,
        body=body,
        timeout=timeout,
        on_frame=on_frame,
        cancel_event=cancel_event,
    )
    if cdp_res is not None:
        return cdp_res
    return _stream_http_raw_impl(
        url=url,
        headers=headers,
        body=body,
        timeout=timeout,
        on_frame=on_frame,
        cancel_event=cancel_event,
        parser=StreamGenerateStreamParser(),
    )


def _refresh_xsrf_threadsafe(
    cookie_str: str,
    rpc_prefix: str,
    failed_xsrf: str,
    state: dict[str, Any],
    base_dir: Path | str | None = None,
) -> str:
    with _XSRF_LOCK:
        disk = web_relay_store.load_state(base_dir)
        cur = str(disk.get("graphql_xsrf") or "")
        if cur and cur != failed_xsrf:
            state["graphql_xsrf"] = cur
            return cur
        try:
            _, new_xsrf = fetch_graphql_xsrf(cookie_str=cookie_str, rpc_prefix=rpc_prefix, timeout=20)
        except Exception:  # noqa: BLE001
            return ""
        if new_xsrf:
            state["graphql_xsrf"] = new_xsrf
            web_relay_store.update_state({"graphql_xsrf": new_xsrf}, base_dir=base_dir)
        return new_xsrf


_CANNED_GEMINI_ERROR_TEXTS = frozenset(
    {
        "i encountered an error doing what you asked. could you try again?",
        "i seem to be encountering an error. can i try something else for you?",
        "i'm offline right now. start a new chat and try again.",
        "i'm having a hard time fulfilling your request. can i help you with something else instead?",
        "i'm having a hard time fulfilling your request. can i help with something else?",
        "sorry, something didn't work as expected. try again.",
        "sorry, something did not work as expected. try again.",
        "temporarily unavailable. try again later.",
        "something went wrong. please try again.",
        "as a language model, i'm not trained to help with that.",
        "i'm a text-based ai and can't assist with that.",
        "i can't help with that.",
        "sebagai model bahasa, saya tidak dirancang untuk membantu soal itu.",
        "sebagai model bahasa, saya tidak dapat membantu dengan itu.",
        "sebagai model bahasa, saya tidak dapat membantu soal itu.",
        "maaf, saya tidak dapat membantu dengan permintaan ini.",
        "saya mengalami kesalahan saat melakukan apa yang anda minta. bisakah anda mencoba lagi?",
        "sepertinya saya mengalami kesalahan. bolehkah saya mencoba sesuatu yang lain untuk anda?",
        "saya kesulitan memenuhi permintaan anda. bisakah saya membantu hal lain sebagai gantinya?",
        "saya mengalami kesalahan saat melakukan apa yang anda minta. bisakah mencoba lagi?",
        "maaf, terjadi kesalahan. silakan coba lagi.",
    }
)


# Wording of Gemini Web's generic failure replies drifts across releases and
# locales; match the stable shapes (short replies opening with an error/offline
# apology) instead of relying only on exact strings.
_CANNED_GEMINI_ERROR_RE = re.compile(
    r"^(?:"
    r"i encountered an error doing what you asked(?:[.,!?]|$)"
    r"|i (?:seem to be |am )?encountering an error(?:[.,!?]|$)"
    r"|i'?m having (?:a hard time fulfilling your request|trouble helping you)(?:[.,!?]|$| out)"
    r"|i'?m sorry,? i'?m having trouble helping you out"
    r"|i'?m offline right now(?:[.,!?]|$)"
    r"|sorry,? something (?:did not|didn'?t) work as expected"
    r"|something went wrong\.? (?:try|please try) again"
    r"|temporarily (?:unavailable|busy)(?:[.,!?]|$)"
    r"|(?:sepertinya )?saya mengalami kesalahan(?:[.,!?]|$| saat)"
    r"|saya kesulitan memenuhi permintaan(?:[.,!?]|$| anda)"
    r"|maaf,? (?:saya )?(?:tidak dapat|tak bisa) membantu(?:[.,!?]|$| dengan| soal)"
    r"|maaf,? terjadi kesalahan(?:[.,!?]|$)"
    r")"
)


_CANNED_GEMINI_ERROR_FULL_RE = re.compile(_CANNED_GEMINI_ERROR_RE.pattern + r"[\s.!?]*$")


def _normalize_gemini_reply_text(text: str) -> str:
    normalized = (
        str(text or "")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    return " ".join(normalized.split()).strip().lower()


def is_canned_gemini_error_text(text: str) -> bool:
    """Return True when the whole reply is one of Gemini Web's canned failures.

    The reference client compares the complete trimmed answer, never a prefix:
    a real answer that merely opens with an apology must not be retried.
    """
    normalized = _normalize_gemini_reply_text(text)
    if not normalized or len(normalized) > 240:
        return False
    if normalized in _CANNED_GEMINI_ERROR_TEXTS:
        return True
    return bool(_CANNED_GEMINI_ERROR_FULL_RE.match(normalized))


def _is_canned_gemini_error(summary: dict[str, Any]) -> str:
    txt = str(summary.get("text") or summary.get("display_text") or "").strip()
    if not txt:
        return ""
    if is_canned_gemini_error_text(txt):
        return txt
    return ""


_RELAY_LOCKS_GUARD = threading.Lock()
_RELAY_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_RAW_WORKER_POLL = threading.local()

_CDP_RECOVERY_GUARD = threading.Lock()
_CDP_BACKOFF_STATE: dict[tuple[str, str], dict[str, Any]] = {}
_CDP_BACKOFF_BASE_SEC = 2.0
_CDP_BACKOFF_MAX_SEC = 30.0
_CDP_CB_FAILURE_THRESHOLD = 3


def _cdp_backoff_key(base_dir: Path | str | None, account_id: str | None) -> tuple[str, str]:
    eff_acct = str(account_id or "default").strip() or "default"
    return (str(web_relay_store.resolve_web_relay_dir(base_dir)), eff_acct)


def _cdp_backoff_remaining(
    base_dir: Path | str | None,
    account_id: str | None,
    *,
    now: float | None = None,
) -> float:
    cur_now = time.monotonic() if now is None else float(now)
    key = _cdp_backoff_key(base_dir, account_id)
    with _CDP_RECOVERY_GUARD:
        entry = _CDP_BACKOFF_STATE.get(key)
        if not entry:
            return 0.0
        rem = float(entry.get("next_retry_at") or 0.0) - cur_now
        return rem if rem > 0.0 else 0.0


def _cdp_circuit_state(
    base_dir: Path | str | None,
    account_id: str | None,
    *,
    now: float | None = None,
) -> tuple[str, float]:
    """Return ('closed'|'open'|'half_open', remaining_cooldown_sec) for scoped CDP circuit breaker."""
    cur_now = time.monotonic() if now is None else float(now)
    key = _cdp_backoff_key(base_dir, account_id)
    with _CDP_RECOVERY_GUARD:
        entry = _CDP_BACKOFF_STATE.get(key)
        if not entry:
            return "closed", 0.0
        failures = int(entry.get("failures") or 0)
        if failures < _CDP_CB_FAILURE_THRESHOLD:
            return "closed", 0.0
        open_until = float(entry.get("open_until") or entry.get("next_retry_at") or 0.0)
        rem = open_until - cur_now
        if rem > 0.0:
            return "open", rem
        return "half_open", 0.0


def _record_cdp_outcome(
    base_dir: Path | str | None,
    account_id: str | None,
    *,
    ok: bool,
    error: str = "",
    hard_failure: bool = True,
    now: float | None = None,
) -> float:
    cur_now = time.monotonic() if now is None else float(now)
    key = _cdp_backoff_key(base_dir, account_id)
    with _CDP_RECOVERY_GUARD:
        if ok:
            _CDP_BACKOFF_STATE.pop(key, None)
            return 0.0
        prev = _CDP_BACKOFF_STATE.get(key) or {}
        prev_failures = int(prev.get("failures") or 0)
        if not hard_failure:
            delay = _CDP_BACKOFF_BASE_SEC
            _CDP_BACKOFF_STATE[key] = {
                "failures": prev_failures,
                "next_retry_at": cur_now + delay,
                "open_until": float(prev.get("open_until") or 0.0),
                "last_error": str(error or ""),
            }
            return delay
        failures = prev_failures + 1
        delay = min(_CDP_BACKOFF_MAX_SEC, _CDP_BACKOFF_BASE_SEC * (2 ** min(failures - 1, 4)))
        open_until = (cur_now + delay) if failures >= _CDP_CB_FAILURE_THRESHOLD else float(prev.get("open_until") or 0.0)
        _CDP_BACKOFF_STATE[key] = {
            "failures": failures,
            "next_retry_at": cur_now + delay,
            "open_until": open_until,
            "last_error": str(error or ""),
        }
        return delay


def _reset_cdp_backoff(base_dir: Path | str | None = None, account_id: str | None = None) -> None:
    with _CDP_RECOVERY_GUARD:
        if base_dir is None and account_id is None:
            _CDP_BACKOFF_STATE.clear()
            return
        _CDP_BACKOFF_STATE.pop(_cdp_backoff_key(base_dir, account_id), None)


def _maybe_precheck_cdp_with_backoff(
    *,
    account_id: str,
    base_dir: Path | str | None,
    max_uses: int | None,
    timeout: int | float,
) -> dict[str, Any]:
    cb_state, cb_rem = _cdp_circuit_state(base_dir, account_id)
    if cb_state == "open":
        return {
            "triggered": False,
            "status": "circuit_open",
            "logged_in": False,
            "backoff_remaining": round(cb_rem, 3),
        }
    rem_backoff = _cdp_backoff_remaining(base_dir, account_id)
    if rem_backoff > 0.0 and cb_state != "half_open":
        return {
            "triggered": False,
            "status": "backoff",
            "logged_in": False,
            "backoff_remaining": round(rem_backoff, 3),
        }
    headless_to = min(10.0, max(3.0, float(timeout) * 0.25))
    try:
        from . import web_relay_cdp

        cdp_res = web_relay_cdp.maybe_refresh_cdp_before_use(
            account_id=account_id,
            base_dir=base_dir,
            max_uses=max_uses,
            headless_timeout_sec=headless_to,
        )
        if cdp_res.get("triggered"):
            st = str(cdp_res.get("status") or "")
            if cdp_res.get("logged_in"):
                _record_cdp_outcome(base_dir, account_id, ok=True)
            elif st in ("error", "expired"):
                _record_cdp_outcome(
                    base_dir,
                    account_id,
                    ok=False,
                    hard_failure=True,
                    error=str(cdp_res.get("error") or st),
                )
            elif st in ("busy", "waiting_login", "cooldown"):
                _record_cdp_outcome(
                    base_dir,
                    account_id,
                    ok=False,
                    hard_failure=False,
                    error=st,
                )
        return cdp_res
    except Exception as exc:
        _record_cdp_outcome(base_dir, account_id, ok=False, hard_failure=True, error=str(exc))
        return {"triggered": True, "status": "error", "logged_in": False, "error": str(exc)}


def _recover_cdp_session_with_backoff(
    *,
    account_id: str,
    base_dir: Path | str | None,
    rem_fn: Callable[[int], int],
    cancel_event: threading.Event | None = None,
    max_attempts: int = 2,
) -> dict[str, Any]:
    cb_state, cb_rem = _cdp_circuit_state(base_dir, account_id)
    if cb_state == "open":
        return {
            "triggered": False,
            "status": "circuit_open",
            "logged_in": False,
            "cooldown_remaining": round(cb_rem, 3),
        }
    eff_attempts = 1 if cb_state == "half_open" else max(1, int(max_attempts))
    last_res: dict[str, Any] = {"triggered": False, "status": "skipped", "logged_in": False}
    for attempt in range(eff_attempts):
        if cancel_event is not None and cancel_event.is_set():
            break
        rem = rem_fn(0)
        if rem < 12:
            break
        if attempt > 0:
            delay = min(1.5, 0.4 * (2 ** (attempt - 1)), max(0.0, float(rem) - 10.0))
            if delay > 0:
                if cancel_event is not None:
                    if cancel_event.wait(delay):
                        break
                else:
                    time.sleep(delay)
        headless_to = min(12.0, max(4.0, float(rem_fn(0)) * 0.4))
        try:
            from . import web_relay_cdp

            cdp_res = web_relay_cdp.maybe_refresh_cdp_before_use(
                account_id=account_id,
                base_dir=base_dir,
                force=True,
                headless_timeout_sec=headless_to,
            )
            last_res = cdp_res
            if cdp_res.get("logged_in"):
                _record_cdp_outcome(base_dir, account_id, ok=True)
                return cdp_res
            st = str(cdp_res.get("status") or "")
            _record_cdp_outcome(
                base_dir,
                account_id,
                ok=False,
                hard_failure=st not in ("busy", "waiting_login", "cooldown", "skipped"),
                error=str(cdp_res.get("error") or st),
            )
            if st in ("skipped", "cooldown") or cdp_res.get("method") == "no_browser":
                break
        except Exception as exc:
            _record_cdp_outcome(base_dir, account_id, ok=False, hard_failure=True, error=str(exc))
            last_res = {"triggered": True, "status": "error", "logged_in": False, "error": str(exc)}
    return last_res


@contextlib.contextmanager
def raw_worker_polling() -> Any:
    """Bypass collab_managed gating inside wait_for_task for Loop A worker polling."""
    prev = getattr(_RAW_WORKER_POLL, "active", False)
    _RAW_WORKER_POLL.active = True
    try:
        yield
    finally:
        _RAW_WORKER_POLL.active = prev


@contextlib.contextmanager
def _acquire_thread_rlock(lock: threading.RLock, *, timeout_sec: float, label: str) -> Any:
    acquired = lock.acquire(timeout=max(0.1, float(timeout_sec)))
    if not acquired:
        raise TimeoutError(f"Timed out waiting for relay lock: {label}")
    try:
        yield
    finally:
        lock.release()


_RELAY_LOCK_DEFAULT_WAIT = 25.0
# Advisory relay turns: they are optional cross-checks, so if the single
# persistent relay is busy (e.g. a slow sidecar debate turn holds the lock) they
# must SKIP rather than fail - otherwise they pollute the failure count and trip
# the relay-degraded breaker on contention that is not a real relay fault.
_ADVISORY_RELAY_PURPOSES = {"mid_task_check", "consult"}
# Stage-2 post-fix review outranks advisory mid-checks that share the same
# persistent relay: it may block much longer for the turn lock and retries
# once before surfacing relay_lock_busy.
_RELAY_LOCK_PRIORITY_WAIT_SEC = {"post_fix_review": 75.0}
_RELAY_LOCK_PRIORITY_RETRIES = {"post_fix_review": 1}


def _get_relay_lock(relay_id: str, base_dir: Path | str | None, *, timeout_sec: float = 120.0) -> Any:
    rid = str(relay_id or "").strip()
    if not rid:
        return contextlib.nullcontext()
    try:
        return web_relay_store.relay_turn_lock(rid, base_dir, timeout_sec=timeout_sec)
    except ValueError:
        key = (str(web_relay_store.resolve_web_relay_dir(base_dir)), rid)
        with _RELAY_LOCKS_GUARD:
            lock = _RELAY_LOCKS.get(key)
            if lock is None:
                lock = threading.RLock()
                _RELAY_LOCKS[key] = lock
            return _acquire_thread_rlock(lock, timeout_sec=timeout_sec, label=rid)


_HANDOVER_SUMMARY_PROMPT = (
    "Ringkas sesi workspace ini secara padat (maksimal 12 poin) sebelum rotasi ke chat baru:\n"
    "1. Tujuan & keputusan arsitektur yang sudah disepakati.\n"
    "2. File & simbol/baris kunci yang sudah dibaca atau diubah.\n"
    "3. Temuan terverifikasi (fact vs inference) dan hasil tes.\n"
    "4. Tugas tersisa atau langkah berikutnya.\n"
    "Jawab ringkas dan faktual tanpa basa-basi."
)

_CONTEXT_LIMIT_ERR_RE = re.compile(
    r"(?:context[\s_-]*(?:length|window|limit)|conversation[\s_-]*(?:too[\s_-]*long|limit)|prompt[\s_-]*too[\s_-]*long|max(?:imum)?[\s_-]*(?:tokens|context))",
    re.IGNORECASE,
)


def _synthesize_local_relay_summary(
    relay_id: str,
    rel: dict[str, Any],
    *,
    rot_reason: str,
    base_dir: Path | str | None = None,
    account_id: str | None = None,
) -> str:
    """Build a deterministic handover summary from recent relay tasks when Web Gemini cannot summarize."""
    lines: list[str] = [
        f"Handover otomatis untuk relay `{relay_id}` (alasan rotasi: {rot_reason}, gen={rel.get('generation', 1)})."
    ]
    seen_files = rel.get("seen_files") if isinstance(rel.get("seen_files"), dict) else {}
    if seen_files:
        lines.append("File yang sudah dibahas: " + ", ".join(list(seen_files.keys())[:12]))
    try:
        tasks = web_relay_store.list_tasks(limit=25, base_dir=base_dir, account_id=account_id)
    except Exception:
        tasks = []
    rel_tasks = [
        t for t in tasks
        if str(t.get("relay_id") or "") == relay_id
        and str(t.get("status") or "") == "completed"
        and str(t.get("display_text") or t.get("text") or "").strip()
    ][:4]
    for t in reversed(rel_tasks):
        p_head = " ".join(str(t.get("prompt") or "").split())[:140]
        a_head = " ".join(str(t.get("display_text") or t.get("text") or "").split())[:240]
        if p_head or a_head:
            lines.append(f"- Q: {p_head} -> A: {a_head}")
    return "\n".join(lines)[:4000]


# --- Sidecar transport (gemini-web2api exe) --------------------------------
# The mature Go sidecar owns the fragile StreamGenerate/TLS/discovery layer;
# FrostByte keeps its task/relay/blackboard contract by calling the sidecar's
# OpenAI-compatible endpoint and writing the SAME result shape back. The relay
# slot lock, pacing and canned-retry stay here because the sidecar has none.

_SIDECAR_MODEL_MAP: dict[str, str] = {
    "auto": "gemini-auto",
    "best": "gemini-auto",
    "smart": "gemini-auto",
    "fast": "gemini-4-hydrogen",
    "flash": "gemini-4-hydrogen",
    "flash-lite": "gemini-flash-lite",
    "hydrogen": "gemini-4-hydrogen",
    "pro": "gemini-4-neon",
    "neon": "gemini-4-neon",
    "thinking": "gemini-4-neon",
    "argon": "gemini-4-argon",
    "ultra": "gemini-4-carbon",
    "carbon": "gemini-4-carbon",
}


def _relay_transport_mode() -> str:
    raw = (os.environ.get("FROSTBYTE_RELAY_TRANSPORT") or "").strip().lower()
    if raw:
        return raw
    # Production default is the sidecar; under tests keep the legacy auto path so
    # existing transport tests are unaffected.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return "auto"
    return "sidecar"


_SIDECAR_HEALTH_CACHE: dict[str, tuple[float, bool]] = {}


def _sidecar_health(base_url: str, timeout: float = 3.0) -> bool:
    import urllib.error
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(base_url.rstrip("/") + "/", timeout=timeout) as resp:
            return 200 <= int(resp.status) < 500
    except Exception:
        return False


def _invalidate_sidecar_health(base_url: str) -> None:
    url = str(base_url or "").strip().rstrip("/")
    if url:
        _SIDECAR_HEALTH_CACHE[url] = (time.time(), False)


def _sidecar_reachable(base_dir: Path | str | None = None, account_id: str | None = None) -> bool:
    url, _key, _model = _sidecar_conf(base_dir, account_id)
    if not url:
        return False
    now = time.time()
    ent = _SIDECAR_HEALTH_CACHE.get(url)
    if ent is not None and (now - ent[0]) < 15.0:
        return ent[1]
    ok = _sidecar_health(url)
    _SIDECAR_HEALTH_CACHE[url] = (now, ok)
    return ok


def _clear_sidecar_health_cache(base_dir: Path | str | None = None, account_id: str | None = None) -> None:
    """Drop the cached sidecar health so the next _sidecar_reachable re-probes instead of
    trusting a stale (often transiently-false) result inside the 15s window. Distinct from
    _invalidate_sidecar_health (which caches False and routes to legacy) - here we want a
    fresh re-probe of the sidecar, not a downgrade."""
    url, _key, _model = _sidecar_conf(base_dir, account_id)
    if url:
        _SIDECAR_HEALTH_CACHE.pop(url, None)


def _cdp_http_path_viable(base_dir: Path | str | None = None, account_id: str | None = None) -> bool:
    """Whether the legacy CDP/HTTP transport can actually authenticate.

    That path needs the /app page's SNlM0e/oPEP7c session; when the relay is known
    logged-out, falling back there only wastes the turn with a spurious 'not logged in'
    (the exact failure that killed expansion when the sidecar blipped). Unknown state is
    treated as viable so the legacy fallback still works when the browser IS logged in."""
    try:
        st = web_relay_store.load_state(base_dir, account_id=account_id) or {}
    except Exception:
        st = {}
    return st.get("logged_in") is not False


def relay_ready_for_dispatch(state: dict[str, Any] | None = None, base_dir: Path | str | None = None) -> bool:
    """Whether the Web Relay can serve a turn right now.

    Legacy transports need FrostByte's logged-in snlm0e session. The sidecar
    authenticates directly from cookie.txt, so a reachable sidecar plus a
    non-empty cookie is sufficient even when the in-process session flag is
    stale (for example right after a restart, before the first sync_session).
    """
    st = state if isinstance(state, dict) else {}
    if not web_relay_store.is_account_auth_healthy(st, base_dir=base_dir, account_id=st.get("account_id")):
        return False
    if st.get("logged_in"):
        return True
    if _relay_transport_mode() == "sidecar" and _sidecar_reachable(base_dir, st.get("account_id")):
        try:
            cookie = web_relay_store.load_cookie(base_dir=base_dir, account_id=st.get("account_id"))
            return bool((cookie or "").strip())
        except Exception:
            return False
    return False


def _sidecar_conf(base_dir: Path | str | None = None, account_id: str | None = None) -> tuple[str, str, str]:
    """Resolve (base_url, api_key, default_model) from state, then env, then defaults."""
    st: dict[str, Any] = {}
    try:
        st = web_relay_store.load_state(base_dir, account_id=account_id) or {}
    except Exception:
        st = {}
    url = str(st.get("sidecar_url") or os.environ.get("FROSTBYTE_SIDECAR_URL") or "http://127.0.0.1:8081").strip().rstrip("/")
    key = str(st.get("sidecar_api_key") or os.environ.get("FROSTBYTE_SIDECAR_KEY") or "sk-gemini").strip()
    default_model = str(st.get("sidecar_default_model") or os.environ.get("FROSTBYTE_SIDECAR_MODEL") or "gemini-4-hydrogen").strip()
    return url, key, default_model


def _map_model_to_sidecar(model: str | None, mode_id: str | None, default_model: str) -> str:
    raw = re.sub(r"[\s_]+", "-", str(model or "").strip().lower())
    if raw in _SIDECAR_MODEL_MAP:
        return _SIDECAR_MODEL_MAP[raw]
    if raw.startswith("gemini-"):
        return raw
    if raw and raw not in ("", "auto"):
        # A catalog id (hex ticket) or unknown name: pass through to the sidecar,
        # which resolves static + dynamically discovered models.
        return raw
    return default_model


def _sidecar_think_suffix(effort: str | None, model: str | None = None) -> str:
    """Map FrostByte effort/model tier to the sidecar's ``@think=N`` (inner[17]).

    The sidecar scale is INVERTED vs intuition (gemini-web2api README: "Thinking Depth
    ... 0=deepest, 4=shallowest"): ``@think=0`` = High (deepest reasoning), ``@think=2`` =
    Medium, ``@think=4`` = Low (shallowest, the standard-model default). A previous mapping
    returned ``@think=4`` for effort=high, which silently requested the SHALLOWEST thinking
    and flipped the Gemini web UI's Thinking toggle to Low even when the operator chose High.
    """
    e = re.sub(r"[\s_]+", "-", str(effort or "").strip().lower())
    m = re.sub(r"[\s_]+", "-", str(model or "").strip().lower())
    if m in ("thinking", "pro-thinking", "4-hydrogen-thinking", "ultra") or e in (
        "high", "extended", "max", "xhigh", "deep-think"
    ):
        return "@think=0"
    if e in ("medium", "med"):
        return "@think=2"
    if e in ("low", "minimal", "min"):
        return "@think=4"
    return ""


def _sidecar_post_with_headers(
    url: str, api_key: str, payload: dict[str, Any], timeout: int, session_id: str = ""
) -> tuple[int, str, dict[str, str]]:
    """POST to the sidecar directly (bypass any inherited HTTP proxy / mitm).

    A stable ``X-Session-Id`` makes the sidecar keep ONE Gemini conversation
    across turns (its auto key is derived from the first message, so without it
    every turn starts a brand-new chat and the relay loses continuity).
    Returns ``(status, body, lowercased_headers)``.
    """
    import urllib.error
    import urllib.request

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    if session_id:
        req.add_header("X-Session-Id", session_id[:128])
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=max(5, int(timeout))) as resp:
            hdrs = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            if "text/event-stream" in str(hdrs.get("content-type") or ""):
                # SSE: the socket timeout applies per read, so a slow-but-alive
                # generation survives as long as tokens keep flowing (idle
                # timeout) instead of dying at a total-duration cap.
                parts: list[str] = []
                model_name = ""
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        obj = json.loads(data)
                    except Exception:
                        continue
                    model_name = str(obj.get("model") or model_name)
                    for choice in obj.get("choices") or []:
                        delta = choice.get("delta") or choice.get("message") or {}
                        content = delta.get("content")
                        if isinstance(content, str):
                            parts.append(content)
                body = json.dumps({
                    "model": model_name,
                    "choices": [{"message": {"content": "".join(parts)}}],
                }, ensure_ascii=False)
                return int(resp.status), body, hdrs
            return int(resp.status), resp.read().decode("utf-8", "replace"), hdrs
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        try:
            hdrs = {str(k).lower(): str(v) for k, v in exc.headers.items()} if exc.headers else {}
        except Exception:
            hdrs = {}
        return int(exc.code), body, hdrs
    except Exception as exc:  # URLError, timeout, etc.
        return 0, f"{type(exc).__name__}: {exc}", {}


def _sidecar_post(url: str, api_key: str, payload: dict[str, Any], timeout: int, session_id: str = "") -> tuple[int, str]:
    """POST to the sidecar directly, returning ``(status, body)``."""
    st, body, _ = _sidecar_post_with_headers(url, api_key, payload, timeout, session_id=session_id)
    return st, body


_ORIG_SIDECAR_POST = _sidecar_post


def _sidecar_session_id(relay_id: str, base_dir: Path | str | None, account_id: str | None) -> str:
    """Stable sidecar session key: same chat within a debate, fresh across debates.

    Ties to the relay generation, which ``_sync_relay_chat`` bumps at debate_start
    (rotate_relay_session), so each new debate gets a new Gemini chat while turns
    inside one debate keep accumulating in the same conversation.
    """
    rid = str(relay_id or "").strip()
    if not rid:
        return ""
    try:
        rel = web_relay_store.load_relay(rid, base_dir, account_id=account_id)
        gen = int(rel.get("generation") or 0)
        return f"{rid}:{gen}"
    except Exception:
        return rid


def _stream_gemini_turn_sidecar(
    *,
    prompt: str,
    model: str | None,
    mode_id: str | None,
    effort: str | None,
    relay_id: str,
    base_dir: Path | str | None,
    account_id: str | None,
    timeout: int,
    deadline: float,
    cancel_event: threading.Event | None,
    workspace_path: str = "",
    session_id: str = "",
    purpose: str = "",
) -> dict[str, Any]:
    started = time.monotonic()
    eff_acct = (
        web_relay_store.validate_account_id(account_id)
        if account_id
        else web_relay_store.get_active_account_id(base_dir)
    )
    if not web_relay_store.is_account_auth_healthy(base_dir=base_dir, account_id=eff_acct):
        return {
            "ok": False,
            "account_id": eff_acct,
            "status": "failed",
            "http_status": "401",
            "timed_out": False,
            "cancelled": False,
            "elapsed": round(time.monotonic() - started, 3),
            "stderr": f"account_auth_unhealthy:{eff_acct}",
            "turn_id": str(uuid.uuid4()),
            "meta": {
                "mode_id": _map_model_to_sidecar(model, mode_id, "gemini-4-hydrogen"),
                "mode_cat_enum": "",
                "transport": "sidecar",
                "sidecar_unreachable": False,
                "auth_gated": True,
                "session_id": str(session_id or "").strip(),
                "gemini_cid": "",
                "sidecar_rollover": False,
                "sidecar_compressed": False,
            },
            "summary": {
                "conversationId": "",
                "requestId": "",
                "responseId": "",
                "phases": [],
                "thoughts": [],
                "status_updates": [],
                "text": "",
                "display_text": "",
                "interactive_prompts": [],
                "errors": [{"message": f"account_auth_unhealthy:{eff_acct}"}],
                "modelAttributionName": "",
                "resolvedModeCategory": "",
            },
        }
    url, key, default_model = _sidecar_conf(base_dir, eff_acct)
    session_id = str(session_id or "").strip() or _sidecar_session_id(relay_id, base_dir, eff_acct)
    side_model = _map_model_to_sidecar(model, mode_id, default_model)
    suffix = _sidecar_think_suffix(effort, model)
    if suffix and "@think=" not in side_model:
        side_model += suffix
    turn_id = str(uuid.uuid4())

    attempts = _relay_max_attempts()
    text = ""
    http_status = ""
    err = ""
    resolved_model = ""
    gemini_cid = ""
    sidecar_rollover = False
    sidecar_compressed = False
    cancelled = False
    sidecar_unreachable = False
    _auth_recovered = False
    attempt = 0
    max_iters = attempts
    while attempt < max_iters:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        if time.monotonic() >= deadline:
            err = err or "sidecar_deadline"
            break
        _relay_pacing_wait(account_id=eff_acct, base_dir=base_dir, cancel_event=cancel_event)
        payload = {
            "model": side_model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": os.environ.get("FROSTBYTE_SIDECAR_STREAM", "1") != "0",
            "user": relay_id or "frostbyte-relay",
        }
        rem = max(5, int(deadline - time.monotonic()))
        if _sidecar_post is _ORIG_SIDECAR_POST:
            st, body, resp_headers = _sidecar_post_with_headers(
                f"{url}/v1/chat/completions", key, payload, timeout=rem, session_id=session_id
            )
        else:
            st, body = _sidecar_post(
                f"{url}/v1/chat/completions", key, payload, timeout=rem, session_id=session_id
            )
            resp_headers = {}
        _relay_note_request_end(account_id=eff_acct, base_dir=base_dir)
        http_status = str(st)
        if st == 200:
            sidecar_unreachable = False
            if resp_headers:
                gemini_cid = str(resp_headers.get("x-gemini-session-id") or "").strip() or gemini_cid
                if str(resp_headers.get("x-gemini-session-rollover") or "").strip().lower() in ("1", "true", "yes"):
                    sidecar_rollover = True
                if str(resp_headers.get("x-gemini-context-compressed") or "").strip().lower() in ("1", "true", "yes"):
                    sidecar_compressed = True
            try:
                obj = json.loads(body)
                choice = (obj.get("choices") or [{}])[0]
                text = str((choice.get("message") or {}).get("content") or "")
                resolved_model = str(obj.get("model") or side_model)
            except Exception as exc:
                err = f"sidecar_parse:{type(exc).__name__}"
                text = ""
            if text.strip() and not is_canned_gemini_error_text(text):
                err = ""
                break
            if text.strip() and is_canned_gemini_error_text(text):
                err = "sidecar_canned"
                text = ""
            elif not text.strip() and not err:
                err = "sidecar_empty_reply"
        else:
            err = f"sidecar_http_{st}"
            if st == 0 or st in (502, 503, 504):
                sidecar_unreachable = True
                _invalidate_sidecar_health(url)
                break
            if st in (401, 403):
                if not _auth_recovered and time.monotonic() + 2.0 < deadline:
                    # Sidecar 401/403 = its upstream Gemini session/cookie is stale, and the
                    # sidecar only self-heals on 400/405, NOT on 401. Re-harvest the ACTIVE
                    # account's session (strictly no account failover), then do a bounded
                    # sidecar reload so gemini-web2api re-reads cookie.txt before 1 retry.
                    _auth_recovered = True
                    try:
                        sync_session(account_id=eff_acct, base_dir=base_dir)
                    except Exception as exc:
                        web_relay_store.mark_account_auth_health(
                            eff_acct,
                            healthy=False,
                            reason=f"sidecar_http_{st}:{type(exc).__name__}",
                            base_dir=base_dir,
                        )
                        break
                    # Expansion must NOT trigger a sidecar reload: a restart is a micro-outage
                    # that fails the OTHER concurrent turns (and expansion has no other turn to
                    # recover for). Expansion only re-harvests the active session (above) and
                    # relies on its patient retry loop to ride out a transient 401 window.
                    if str(purpose or "").strip().lower() != "expansion":
                        try:
                            from . import sidecar_manager

                            parsed_port = urllib.parse.urlparse(url).port
                            sidecar_manager.reload_sidecar(
                                port=parsed_port,
                                timeout=min(10.0, max(2.0, deadline - time.monotonic())),
                                # Conservative: a reload restarts the sidecar (brief outage) that can
                                # fail OTHER concurrent turns and the NEXT session's preflight. Fire at
                                # most rarely so it is a last-resort recovery, not a routine blip.
                                cooldown_sec=180.0,
                                max_reloads_per_window=1,
                                window_sec=600.0,
                            )
                            _clear_sidecar_health_cache(base_dir, eff_acct)
                        except Exception:
                            pass
                    if attempt + 1 >= max_iters:
                        max_iters += 1
                else:
                    # Recovery already attempted this turn (or no budget left): mark the
                    # active account auth-unhealthy and stop immediately (no failover).
                    web_relay_store.mark_account_auth_health(
                        eff_acct,
                        healthy=False,
                        reason=f"sidecar_http_{st}_persisted",
                        base_dir=base_dir,
                    )
                    break
        attempt += 1
        if attempt < max_iters and time.monotonic() + 2.0 < deadline:
            time.sleep(min(4.0, 2.0 ** (attempt - 1)))

    ok = bool(text.strip()) and not err
    summary: dict[str, Any] = {
        "conversationId": gemini_cid,
        "requestId": "",
        "responseId": "",
        "phases": (["COMPLETED"] if ok else []),
        "thoughts": [],
        "status_updates": [],
        "text": text,
        "display_text": text,
        "interactive_prompts": [],
        "errors": ([] if ok else [{"message": err or "sidecar_failed"}]),
        "modelAttributionName": resolved_model,
        "resolvedModeCategory": "",
    }
    elapsed = round(time.monotonic() - started, 3)
    if ok and relay_id:
        try:
            web_relay_store.record_relay_turn(
                relay_id,
                prompt_chars=len(prompt or ""),
                output_chars=len(text),
                workspace_path=workspace_path,
                count_turn=True,
                base_dir=base_dir,
                account_id=eff_acct,
            )
        except Exception:
            pass
    if cancelled:
        status_label = "cancelled"
    elif ok:
        status_label = "completed"
    else:
        status_label = "failed"
    return {
        "ok": ok,
        "account_id": eff_acct,
        "status": status_label,
        "http_status": http_status,
        "timed_out": (not ok and not cancelled and time.monotonic() >= deadline),
        "cancelled": cancelled,
        "elapsed": elapsed,
        "stderr": err,
        "turn_id": turn_id,
        "meta": {
            "mode_id": side_model,
            "mode_cat_enum": "",
            "transport": "sidecar",
            "sidecar_unreachable": (not ok and sidecar_unreachable),
            "session_id": session_id,
            "gemini_cid": gemini_cid,
            "sidecar_rollover": sidecar_rollover,
            "sidecar_compressed": sidecar_compressed,
        },
        "summary": summary,
    }


def _tier_fallback_turn(*, prompt, model, effort, relay_id, base_dir, account_id,
                        cancel_event, workspace_path, session_id, purpose, failed):
    """One bounded fast/low retry when a pro/thinking sidecar turn fails.

    The pro/thinking backend queue can stall for hours (pre-header
    sidecar_http_0) while fast stays healthy. Returns the fallback result
    (annotated in meta.tier_fallback) or None when not applicable/failed.
    Disable with FROSTBYTE_RELAY_TIER_FALLBACK=0.
    """
    if str(model or "").strip().lower() not in ("pro", "thinking"):
        return None
    if os.environ.get("FROSTBYTE_RELAY_TIER_FALLBACK", "1") == "0":
        return None
    fb = _stream_gemini_turn_sidecar(
        prompt=prompt, model="fast", mode_id=None, effort="low",
        relay_id=relay_id, base_dir=base_dir, account_id=account_id,
        timeout=60, deadline=time.monotonic() + 60.0,
        cancel_event=cancel_event, workspace_path=workspace_path,
        session_id=session_id, purpose=purpose,
    )
    if not fb.get("ok"):
        return None
    fb.setdefault("meta", {})["tier_fallback"] = {
        "from_model": str(model),
        "from_effort": str(effort),
        "reason": str((failed or {}).get("stderr") or (failed or {}).get("status") or ""),
    }
    return fb


def stream_gemini_turn(
    *,
    prompt: str,
    state: dict[str, Any] | None = None,
    cookie_str: str | None = None,
    model: str | None = None,
    mode_id: str | None = None,
    effort: str | None = None,
    conversation_id: str = "",
    parent_request_id: str = "",
    parent_response_id: str = "",
    relay_id: str = "",
    dm: bool = False,
    timeout: int = 180,
    allow_unauth: bool = False,
    on_frame: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    workspace_path: str = "",
    max_turns: int | None = None,
    max_chars: int | None = None,
    cdp_max_uses: int | None = None,
    purpose: str = "",
    session_id: str = "",
    _allow_canned_fallback: bool = True,
    _force_cdp_check: bool = False,
) -> dict[str, Any]:
    """Execute one Gemini Web turn with auto-XSRF refresh & interactive card hydration."""
    # Waiting for the slot must not eat the turn's own budget: the deadline
    # starts once the slot is held, like the reference client's one concurrent
    # request per session.
    try:
        slot_wait_cap = float(os.environ.get("FROSTBYTE_RELAY_SLOT_WAIT_SEC", "90") or 90)
    except ValueError:
        slot_wait_cap = 90.0
    slot_wait_deadline = time.monotonic() + max(15.0, slot_wait_cap)
    _mode = _relay_transport_mode()
    if cookie_str is None and not allow_unauth:
        eff_acct_gate = (
            web_relay_store.validate_account_id(account_id)
            if account_id
            else web_relay_store.get_active_account_id(base_dir)
        )
        st_gate = state if isinstance(state, dict) else web_relay_store.load_state(base_dir, account_id=eff_acct_gate)
        if not web_relay_store.is_account_auth_healthy(st_gate, base_dir=base_dir, account_id=eff_acct_gate):
            return {
                "ok": False,
                "account_id": eff_acct_gate,
                "status": "failed",
                "http_status": "401",
                "timed_out": False,
                "cancelled": False,
                "elapsed": 0.0,
                "stderr": f"account_auth_unhealthy:{eff_acct_gate}",
                "turn_id": "",
                "meta": {"transport": _mode, "auth_gated": True},
                "summary": {
                    "conversationId": "", "requestId": "", "responseId": "",
                    "phases": [], "thoughts": [], "status_updates": [],
                    "text": "", "display_text": "", "interactive_prompts": [],
                    "errors": [{"message": f"account_auth_unhealthy:{eff_acct_gate}"}],
                    "modelAttributionName": "", "resolvedModeCategory": "",
                },
            }
    _use_sidecar = _mode == "sidecar" and _sidecar_reachable(base_dir, account_id)
    should_precheck_cdp = (
        cookie_str is None
        and state is None
        and not allow_unauth
        and not _use_sidecar
        and (not os.environ.get("PYTEST_CURRENT_TEST") or _force_cdp_check)
    )
    if should_precheck_cdp:
        eff_acct_pre = (
            web_relay_store.validate_account_id(account_id)
            if account_id
            else web_relay_store.get_active_account_id(base_dir)
        )
        _maybe_precheck_cdp_with_backoff(
            account_id=eff_acct_pre,
            base_dir=base_dir,
            max_uses=cdp_max_uses,
            timeout=timeout,
        )
    prio_key = str(purpose or "").strip()
    prio_wait = _RELAY_LOCK_PRIORITY_WAIT_SEC.get(prio_key)
    lock_retries = int(_RELAY_LOCK_PRIORITY_RETRIES.get(prio_key, 0)) if prio_wait else 0
    lock_wait = 0.0
    for attempt in range(1 + lock_retries):
        rem_for_lock = max(1.0, slot_wait_deadline - time.monotonic())
        if prio_wait:
            lock_wait = min(float(prio_wait), rem_for_lock)
        else:
            lock_wait = min(_RELAY_LOCK_DEFAULT_WAIT, max(5.0, float(timeout) * 0.35), rem_for_lock)
        entered = False
        try:
            lock_ctx = _get_relay_lock(relay_id, base_dir, timeout_sec=lock_wait)
            try:
                lock_ctx.__enter__()
                entered = True
                deadline = time.monotonic() + max(15.0, float(timeout))
                fallback_cdp = should_precheck_cdp
                if _use_sidecar:
                    sidecar_res = _stream_gemini_turn_sidecar(
                        prompt=prompt,
                        model=model,
                        mode_id=mode_id,
                        effort=effort,
                        relay_id=relay_id,
                        base_dir=base_dir,
                        account_id=account_id,
                        timeout=timeout,
                        deadline=deadline,
                        cancel_event=cancel_event,
                        workspace_path=workspace_path,
                        session_id=session_id,
                        purpose=purpose,
                    )
                    if (
                        not sidecar_res.get("ok")
                        and not sidecar_res.get("cancelled")
                        and bool((sidecar_res.get("meta") or {}).get("sidecar_unreachable"))
                        and time.monotonic() < deadline
                    ):
                        # Sidecar died inside the 15s health-cache window. Only downgrade to
                        # the legacy CDP/HTTP transport when that path can actually authenticate.
                        # In a sidecar-primary setup the exported cookie often lacks SNlM0e/oPEP7c,
                        # so a blind fallback returns a spurious 'not logged in' and wastes the
                        # turn (this is what killed expansion). When CDP/HTTP is not viable, drop
                        # the stale health cache and return the sidecar error so the caller re-probes
                        # and retries the sidecar (which auto-recovers) instead.
                        if _cdp_http_path_viable(base_dir, account_id):
                            fallback_cdp = (
                                cookie_str is None
                                and state is None
                                and not allow_unauth
                                and (not os.environ.get("PYTEST_CURRENT_TEST") or _force_cdp_check)
                            )
                            if fallback_cdp:
                                eff_acct_fb = (
                                    web_relay_store.validate_account_id(account_id)
                                    if account_id
                                    else web_relay_store.get_active_account_id(base_dir)
                                )
                                _maybe_precheck_cdp_with_backoff(
                                    account_id=eff_acct_fb,
                                    base_dir=base_dir,
                                    max_uses=cdp_max_uses,
                                    timeout=max(5, int(deadline - time.monotonic())),
                                )
                        else:
                            _clear_sidecar_health_cache(base_dir, account_id)
                            fb = _tier_fallback_turn(
                                prompt=prompt, model=model, effort=effort,
                                relay_id=relay_id, base_dir=base_dir,
                                account_id=account_id, cancel_event=cancel_event,
                                workspace_path=workspace_path, session_id=session_id,
                                purpose=purpose, failed=sidecar_res,
                            )
                            return fb if fb is not None else sidecar_res
                    elif not sidecar_res.get("ok") and not sidecar_res.get("cancelled"):
                        fb = _tier_fallback_turn(
                            prompt=prompt, model=model, effort=effort,
                            relay_id=relay_id, base_dir=base_dir,
                            account_id=account_id, cancel_event=cancel_event,
                            workspace_path=workspace_path, session_id=session_id,
                            purpose=purpose, failed=sidecar_res,
                        )
                        return fb if fb is not None else sidecar_res
                    elif not sidecar_res.get("ok") and not sidecar_res.get("cancelled"):
                        fb = _tier_fallback_turn(
                            prompt=prompt, model=model, effort=effort,
                            relay_id=relay_id, base_dir=base_dir,
                            account_id=account_id, cancel_event=cancel_event,
                            workspace_path=workspace_path, session_id=session_id,
                            purpose=purpose, failed=sidecar_res,
                        )
                        return fb if fb is not None else sidecar_res
                    else:
                        return sidecar_res
                unlocked_res = _stream_gemini_turn_unlocked(
                    prompt=prompt,
                    state=state,
                    cookie_str=cookie_str,
                    model=model,
                    mode_id=mode_id,
                    effort=effort,
                    conversation_id=conversation_id,
                    parent_request_id=parent_request_id,
                    parent_response_id=parent_response_id,
                    relay_id=relay_id,
                    dm=dm,
                    timeout=timeout,
                    allow_unauth=allow_unauth,
                    on_frame=on_frame,
                    cancel_event=cancel_event,
                    account_id=account_id,
                    base_dir=base_dir,
                    workspace_path=workspace_path,
                    max_turns=max_turns,
                    max_chars=max_chars,
                    cdp_max_uses=cdp_max_uses,
                    _allow_canned_fallback=_allow_canned_fallback,
                    _force_cdp_check=_force_cdp_check,
                    _pre_cdp_checked=fallback_cdp,
                    _allow_cdp_recovery=fallback_cdp,
                    _deadline=deadline,
                )
                if not unlocked_res.get("ok") and not unlocked_res.get("cancelled"):
                    fb = _tier_fallback_turn(
                        prompt=prompt, model=model, effort=effort,
                        relay_id=relay_id, base_dir=base_dir,
                        account_id=account_id, cancel_event=cancel_event,
                        workspace_path=workspace_path, session_id=session_id,
                        purpose=purpose, failed=unlocked_res,
                    )
                    if fb is not None:
                        return fb
                return unlocked_res
            finally:
                if entered:
                    lock_ctx.__exit__(None, None, None)
        except TimeoutError as exc:
            if not entered and attempt < lock_retries and (slot_wait_deadline - time.monotonic()) > 6.0:
                time.sleep(2.0)
                continue
            if str(purpose or "").strip().lower() in _ADVISORY_RELAY_PURPOSES:
                return {
                    "ok": False,
                    "account_id": account_id,
                    "status": "skipped",
                    "http_status": "",
                    "timed_out": False,
                    "cancelled": False,
                    "elapsed": 0.0,
                    "stderr": f"relay_lock_busy:{relay_id}:advisory_skip",
                    "turn_id": "",
                    "meta": {"transport": "advisory_skip"},
                    "summary": {
                        "conversationId": "", "requestId": "", "responseId": "",
                        "phases": [], "thoughts": [], "status_updates": [],
                        "text": "", "display_text": "", "interactive_prompts": [],
                        "errors": [], "modelAttributionName": "", "resolvedModeCategory": "",
                        "skipped": "relay_lock_busy",
                    },
                }
            raise TimeoutError(f"relay_lock_busy:{relay_id}:waited_{int(lock_wait)}s ({exc})") from exc


def _stream_gemini_turn_unlocked(
    *,
    prompt: str,
    state: dict[str, Any] | None = None,
    cookie_str: str | None = None,
    model: str | None = None,
    mode_id: str | None = None,
    effort: str | None = None,
    conversation_id: str = "",
    parent_request_id: str = "",
    parent_response_id: str = "",
    relay_id: str = "",
    dm: bool = False,
    timeout: int = 180,
    allow_unauth: bool = False,
    on_frame: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    workspace_path: str = "",
    max_turns: int | None = None,
    max_chars: int | None = None,
    cdp_max_uses: int | None = None,
    _allow_canned_fallback: bool = True,
    _skip_rotation: bool = False,
    _force_cdp_check: bool = False,
    _pre_cdp_checked: bool = False,
    _allow_cdp_recovery: bool | None = None,
    _cdp_retried: bool = False,
    _deadline: float | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    eff_acct = (
        web_relay_store.validate_account_id(account_id)
        if account_id
        else web_relay_store.get_active_account_id(base_dir)
    )
    if not web_relay_store.is_account_auth_healthy(base_dir=base_dir, account_id=eff_acct):
        return {
            "ok": False,
            "account_id": eff_acct,
            "status": "failed",
            "http_status": "401",
            "timed_out": False,
            "cancelled": False,
            "elapsed": round(time.monotonic() - started, 3),
            "stderr": f"account_auth_unhealthy:{eff_acct}",
            "turn_id": str(uuid.uuid4()),
            "meta": {
                "mode_id": _map_model_to_sidecar(model, mode_id, "gemini-4-hydrogen"),
                "mode_cat_enum": "",
                "transport": "sidecar",
                "sidecar_unreachable": False,
                "auth_gated": True,
                "session_id": str(session_id or "").strip(),
                "gemini_cid": "",
                "sidecar_rollover": False,
                "sidecar_compressed": False,
            },
            "summary": {
                "conversationId": "",
                "requestId": "",
                "responseId": "",
                "phases": [],
                "thoughts": [],
                "status_updates": [],
                "text": "",
                "display_text": "",
                "interactive_prompts": [],
                "errors": [{"message": f"account_auth_unhealthy:{eff_acct}"}],
                "modelAttributionName": "",
                "resolvedModeCategory": "",
            },
        }
    should_check_cdp = (
        cookie_str is None
        and state is None
        and not allow_unauth
        and not _skip_rotation
        and (not os.environ.get("PYTEST_CURRENT_TEST") or _force_cdp_check)
    )
    can_cdp_recover = should_check_cdp if _allow_cdp_recovery is None else bool(_allow_cdp_recovery)
    if should_check_cdp and not _pre_cdp_checked:
        _maybe_precheck_cdp_with_backoff(
            account_id=eff_acct,
            base_dir=base_dir,
            max_uses=cdp_max_uses,
            timeout=timeout,
        )
    local_state = dict(state) if state is not None else web_relay_store.load_state(base_dir, account_id=eff_acct)
    eff_cookie = (cookie_str if cookie_str is not None else web_relay_store.load_cookie(base_dir, account_id=eff_acct)).strip()
    if not eff_cookie and not allow_unauth:
        raise RuntimeError("Not logged in to Gemini Web. Run fb_web_login first.")

    if relay_id and not conversation_id:
        rel = web_relay_store.load_relay(relay_id, base_dir, account_id=eff_acct)
        if not _skip_rotation and rel.get("conversation_id"):
            need_rot, rot_reason = web_relay_store.should_rotate_relay(
                rel, max_turns=max_turns, max_chars=max_chars
            )
            if need_rot:
                handover_txt = ""
                try:
                    sum_res = _stream_gemini_turn_unlocked(
                        prompt=_HANDOVER_SUMMARY_PROMPT,
                        state=local_state,
                        cookie_str=eff_cookie,
                        model="fast",
                        effort="low",
                        conversation_id=str(rel.get("conversation_id") or ""),
                        parent_request_id=str(rel.get("parent_request_id") or ""),
                        parent_response_id=str(rel.get("parent_response_id") or ""),
                        relay_id=relay_id,
                        timeout=min(25, max(15, int(timeout))),
                        allow_unauth=allow_unauth,
                        account_id=eff_acct,
                        base_dir=base_dir,
                        _allow_canned_fallback=False,
                        _skip_rotation=True,
                    )
                    if sum_res.get("ok"):
                        s_map = sum_res.get("summary") or {}
                        handover_txt = str(s_map.get("display_text") or s_map.get("text") or "").strip()
                except Exception:
                    handover_txt = ""
                if not handover_txt:
                    handover_txt = _synthesize_local_relay_summary(
                        relay_id,
                        rel,
                        rot_reason=rot_reason,
                        base_dir=base_dir,
                        account_id=eff_acct,
                    )
                rel = web_relay_store.rotate_relay_session(
                    relay_id,
                    summary=handover_txt,
                    reason=rot_reason,
                    base_dir=base_dir,
                    account_id=eff_acct,
                )
        conversation_id = str(rel.get("conversation_id") or "")
        parent_request_id = parent_request_id or str(rel.get("parent_request_id") or "")
        parent_response_id = parent_response_id or str(rel.get("parent_response_id") or "")
        if not conversation_id and not _skip_rotation:
            handover, gen = web_relay_store.consume_relay_handover(
                relay_id, base_dir=base_dir, account_id=eff_acct
            )
            if handover:
                prompt = f"[Workspace Context Handover Summary (Chat Gen {gen})]\n{handover}\n\n{prompt}"

    orig_conversation_id = conversation_id
    orig_parent_request_id = parent_request_id
    orig_parent_response_id = parent_response_id
    leaf_reconciled = False

    turn_id = str(uuid.uuid4())
    _, variables, meta = build_graphql_payloads(
        prompt=prompt,
        turn_id=turn_id,
        state=local_state,
        model=model,
        mode_id=mode_id,
        effort=effort,
        conversation_id=conversation_id,
        parent_request_id=parent_request_id,
        parent_response_id=parent_response_id,
        dm=dm,
    )

    bl = str(local_state.get("bl") or DEFAULT_BL)
    rpc_prefix = normalize_rpc_prefix(str(local_state.get("rpc_prefix") or DEFAULT_RPC_PREFIX))
    eff_locale = str(local_state.get("account_locale") or "en-US")
    body = json.dumps(
        {"querySignature": GQL_SUB_SIGNATURE, "variables": variables},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    endpoints = build_rpc_endpoints(rpc_prefix)
    gql_sub_url = endpoints["gql_sub_url"]
    stream_generate_url = endpoints["stream_generate_url"]
    ext_525001261 = build_ext_525001261(
        bl=bl,
        locale=eff_locale,
        mode_category_num=meta["mode_cat_num"],
        thinking_level_num=meta["thinking_num"],
        mode_id=meta["mode_id"],
    )

    started = time.monotonic()
    deadline = float(_deadline) if _deadline is not None else started + max(15.0, float(timeout))

    def _rem_timeout(min_s: int = 5) -> int:
        return max(min_s, int(deadline - time.monotonic()))

    used_stream_generate = _relay_protocol() != "gql"
    http_status = ""
    body_text = ""
    items: list[dict[str, Any]] = []
    timed_out = False
    stderr_text = ""
    cancelled = False
    has_sg_auth_err = False

    if not used_stream_generate:
        xsrf = str(local_state.get("graphql_xsrf") or "")
        if not xsrf and eff_cookie and not allow_unauth:
            xsrf = _refresh_xsrf_threadsafe(eff_cookie, rpc_prefix, "", local_state, base_dir=base_dir)

        def _build_headers(token: str) -> list[str]:
            eff_origin = _get_origin()
            hdrs = [
                f"Origin: {eff_origin}",
                f"Referer: {eff_origin}/",
                "Content-Type: application/json",
                "Accept: application/json",
                f"X-Framework-XSRF-Token: {token}",
                f"x-goog-ext-525001261-bin: {ext_525001261}",
            ]
            if eff_cookie:
                hdrs.append(f"Cookie: {eff_cookie}")
            hdrs.extend(_auth_headers(eff_cookie, str(local_state.get("authuser") or "")))
            return hdrs

        gql_cap = min(_rem_timeout(), max(10, min(18, int(timeout) // 4)))
        http_status, body_text, items, timed_out, stderr_text, cancelled = _run_stream_with_disconnect_retry(
            _stream_http_raw_callback,
            url=gql_sub_url,
            headers=_build_headers(xsrf),
            body=body,
            timeout_fn=lambda cap=gql_cap: min(_rem_timeout(), cap),
            rem_fn=_rem_timeout,
            on_frame=on_frame,
            cancel_event=cancel_event,
        )

        if not cancelled and time.monotonic() < deadline and _is_xsrf_400_error(http_status, body_text) and eff_cookie:
            new_xsrf = _refresh_xsrf_threadsafe(eff_cookie, rpc_prefix, xsrf, local_state, base_dir=base_dir)
            if new_xsrf and time.monotonic() < deadline:
                http_status, body_text, items, timed_out, stderr_text, cancelled = _run_stream_with_disconnect_retry(
                    _stream_http_raw_callback,
                    url=gql_sub_url,
                    headers=_build_headers(new_xsrf),
                    body=body,
                    timeout_fn=_rem_timeout,
                    rem_fn=_rem_timeout,
                    on_frame=on_frame,
                    cancel_event=cancel_event,
                )

        if not cancelled and ((not timed_out and http_status == "404") or (timed_out and not items and _rem_timeout(0) >= 15)):
            used_stream_generate = True

    if used_stream_generate and not cancelled and time.monotonic() < deadline:
        if not str(local_state.get("snlm0e") or "") and eff_cookie and not allow_unauth:
            refreshed = sync_session(cookie_str=eff_cookie, account_id=eff_acct, base_dir=base_dir)
            local_state.update(refreshed)

        def _build_sg_request(st_cur: dict[str, Any]) -> tuple[str, list[str], str]:
            eff_origin = _get_origin()
            cur_bl = str(st_cur.get("bl") or bl or DEFAULT_BL)
            cur_sid = str(st_cur.get("f_sid") or "")
            cur_at = str(st_cur.get("snlm0e") or "")
            cur_pref = normalize_rpc_prefix(str(st_cur.get("rpc_prefix") or rpc_prefix))
            hl = (str(st_cur.get("account_locale") or "en").split("-")[0] or "en").strip()
            reqid = str(random.randint(10000, 99999))
            sg_base = build_rpc_endpoints(cur_pref)["stream_generate_url"]
            sg_url = (
                f"{sg_base}?at={urllib.parse.quote(cur_at, safe='')}"
                f"&bl={urllib.parse.quote(cur_bl, safe='')}"
                f"&f.sid={urllib.parse.quote(cur_sid, safe='')}"
                f"&hl={urllib.parse.quote(hl, safe='')}&_reqid={reqid}&rt=c"
            )
            req_uuid = str(uuid.uuid4()).upper()
            # The web client keeps one client-session id for its whole lifetime;
            # only the per-request jspb id changes between turns and retries.
            generation_id = str(st_cur.get("client_generation_id") or "").strip()
            if not generation_id:
                generation_id = str(uuid.uuid4()).upper()
                st_cur["client_generation_id"] = generation_id
                web_relay_store.update_state(
                    {"client_generation_id": generation_id},
                    base_dir=base_dir,
                    account_id=eff_acct,
                )
            if conversation_id or parent_request_id or parent_response_id:
                ctx_meta: list[Any] = [
                    conversation_id or "",
                    parent_request_id or "",
                    parent_response_id or "",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "",
                ]
            else:
                ctx_meta = ["", "", "", None, None, None, None, None, None, ""]
            mode_id_val = str(meta.get("mode_id") or "")
            mode_cat_num = int(meta.get("mode_cat_num") or 1)
            cap_val, cap_field_val, model_number = _stream_model_route(
                st_cur, mode_id_val, mode_cat_num
            )
            thinking_flag = stream_thinking_flag(str(meta.get("effort_input") or effort or ""))
            inner_req: list[Any] = [None] * 81
            inner_req[0] = [prompt, 0, None, None, None, None, 0]
            inner_req[1] = [hl]
            inner_req[2] = ctx_meta
            inner_req[6] = [1]
            inner_req[7] = 1
            inner_req[10] = 1
            inner_req[11] = 0
            inner_req[17] = [[0]]
            inner_req[18] = 0
            inner_req[27] = 1
            inner_req[30] = [4]
            inner_req[41] = [1]
            inner_req[53] = 0
            inner_req[59] = req_uuid
            inner_req[61] = []
            inner_req[68] = 1
            inner_req[79] = model_number
            inner_req[80] = thinking_flag
            inner_payload = json.dumps(inner_req, ensure_ascii=False, separators=(",", ":"))
            f_req = json.dumps([None, inner_payload], ensure_ascii=False, separators=(",", ":"))
            sg_body = urllib.parse.urlencode({"f.req": f_req, "at": cur_at})
            sg_hdrs = [
                "Content-Type: application/x-www-form-urlencoded;charset=UTF-8",
                f"Origin: {eff_origin}",
                f"Referer: {eff_origin}/",
                "X-Same-Domain: 1",
                f'x-goog-ext-525005358-jspb: ["{req_uuid}",1]',
            ]
            if eff_cookie:
                sg_hdrs.append(f"Cookie: {eff_cookie}")
            sg_hdrs.extend(_auth_headers(eff_cookie, str(st_cur.get("authuser") or "")))
            if mode_id_val:
                hdr_val = build_stream_model_header(
                    model_id=mode_id_val,
                    mode_category_num=mode_cat_num,
                    session_id=generation_id,
                    capacity_tail=cap_val,
                    capacity_field=cap_field_val,
                    model_number=model_number,
                    thinking_flag=thinking_flag,
                )
                sg_hdrs.extend(
                    [
                        f"X-Goog-Ext-525001261-Jspb: {hdr_val}",
                        "x-goog-ext-73010989-jspb: [0]",
                        "x-goog-ext-73010990-jspb: [0,0,0]",
                    ]
                )
            return sg_url, sg_hdrs, sg_body

        _relay_pacing_wait(account_id=eff_acct, base_dir=base_dir, cancel_event=cancel_event)
        sg_url, sg_hdrs, sg_body = _build_sg_request(local_state)
        http_status, body_text, items, timed_out, stderr_text, cancelled = _run_stream_with_disconnect_retry(
            _stream_generate_http_callback,
            url=sg_url,
            headers=sg_hdrs,
            body=sg_body,
            timeout_fn=_rem_timeout,
            rem_fn=_rem_timeout,
            on_frame=on_frame,
            cancel_event=cancel_event,
        )
        _relay_note_request_end(account_id=eff_acct, base_dir=base_dir)
        has_sg_auth_err = any(
            isinstance(it, dict)
            and isinstance(it.get("error"), dict)
            and it["error"].get("code") in (13, 1037, 1052, 1067)
            for it in items
        )
        if not cancelled and not timed_out and time.monotonic() < deadline and eff_cookie and (http_status in ("400", "401", "403") or has_sg_auth_err):
            refreshed = sync_session(cookie_str=eff_cookie, account_id=eff_acct, base_dir=base_dir)
            local_state.update(refreshed)
            if conversation_id and any(
                isinstance(it, dict) and isinstance(it.get("error"), dict) and it["error"].get("code") == 13
                for it in items
            ):
                turns: list[dict[str, Any]] = []
                for _attempt in range(2):
                    try:
                        turns = fetch_conversation_turns(
                            conversation_id,
                            local_state,
                            eff_cookie,
                            limit=5,
                            timeout=min(15, _rem_timeout()),
                        )
                    except Exception:
                        turns = []
                    if turns:
                        break
                    time.sleep(0.4)
                updated_leaf = False
                for t_cand in turns:
                    new_req = str(t_cand.get("requestId") or "").strip()
                    new_resp = str(t_cand.get("responseId") or "").strip()
                    if new_req and (new_req != parent_request_id or new_resp != parent_response_id):
                        parent_request_id = new_req
                        parent_response_id = new_resp
                        updated_leaf = True
                        leaf_reconciled = True
                        break
                if not updated_leaf and parent_response_id:
                    parent_response_id = ""
            sg_url, sg_hdrs, sg_body = _build_sg_request(local_state)
            http_status, body_text, items, timed_out, stderr_text, cancelled = _run_stream_with_disconnect_retry(
                _stream_generate_http_callback,
                url=sg_url,
                headers=sg_hdrs,
                body=sg_body,
                timeout_fn=_rem_timeout,
                rem_fn=_rem_timeout,
                on_frame=on_frame,
                cancel_event=cancel_event,
            )
        has_sg_err_13 = any(
            isinstance(it, dict)
            and isinstance(it.get("error"), dict)
            and it["error"].get("code") == 13
            for it in items
        )
        if not cancelled and not timed_out and time.monotonic() < deadline and conversation_id and has_sg_err_13:
            if relay_id and not _skip_rotation:
                rel_cur = web_relay_store.load_relay(relay_id, base_dir, account_id=eff_acct)
                fb_sum = _synthesize_local_relay_summary(
                    relay_id,
                    rel_cur,
                    rot_reason="rpc_err_13",
                    base_dir=base_dir,
                    account_id=eff_acct,
                )
                web_relay_store.rotate_relay_session(
                    relay_id,
                    summary=fb_sum,
                    reason="rpc_err_13",
                    base_dir=base_dir,
                    account_id=eff_acct,
                )
                handover, gen = web_relay_store.consume_relay_handover(
                    relay_id, base_dir=base_dir, account_id=eff_acct
                )
                if handover:
                    prompt = f"[Workspace Context Handover Summary (Chat Gen {gen})]\n{handover}\n\n{prompt}"
                    _, _, meta = build_graphql_payloads(
                        prompt=prompt,
                        turn_id=turn_id,
                        state=local_state,
                        model=model,
                        mode_id=mode_id,
                        effort=effort,
                        conversation_id="",
                        parent_request_id="",
                        parent_response_id="",
                        dm=dm,
                    )
            conversation_id = ""
            parent_request_id = ""
            parent_response_id = ""
            sg_url, sg_hdrs, sg_body = _build_sg_request(local_state)
            http_status, body_text, items, timed_out, stderr_text, cancelled = _run_stream_with_disconnect_retry(
                _stream_generate_http_callback,
                url=sg_url,
                headers=sg_hdrs,
                body=sg_body,
                timeout_fn=_rem_timeout,
                rem_fn=_rem_timeout,
                on_frame=on_frame,
                cancel_event=cancel_event,
            )

    def _decode_items() -> list[dict[str, Any]]:
        if items:
            return items
        if not body_text:
            return []
        return (
            decode_stream_generate_items(body_text)
            if used_stream_generate
            else decode_json_stream_items(body_text)
        )

    def _summarize_items(cur_items: list[dict[str, Any]]) -> dict[str, Any]:
        out = summarize_graphql_items(cur_items) if cur_items else {
            "conversationId": conversation_id,
            "requestId": "",
            "responseId": "",
            "phases": [],
            "thoughts": [],
            "status_updates": [],
            "text": "",
            "display_text": "",
            "interactive_prompts": [],
            "errors": [],
            "modelAttributionName": "",
            "resolvedModeCategory": "",
        }
        if not cancelled:
            out = web_relay_cards.hydrate_interactive_summary(
                out,
                fetch_turns_fn=lambda cid, lim: fetch_conversation_turns(cid, local_state, eff_cookie, limit=lim),
            )
        return out

    def _mark_canned(sum_one: dict[str, Any]) -> str:
        hit = _is_canned_gemini_error(sum_one)
        if hit:
            errs = list(sum_one.get("errors") or [])
            errs.append({"message": hit})
            sum_one["errors"] = errs
        return hit

    items = _decode_items()
    summary = _summarize_items(items)
    canned_err = _mark_canned(summary)

    # Retry a canned or empty answer the way the web UI's "Redo" does: same
    # conversation, brand-new request id and _reqid, short backoff. Session and
    # chat rotation stay reserved for the case where every attempt fails.
    attempts_used = 1
    max_attempts = _relay_max_attempts()
    while (
        used_stream_generate
        and not cancelled
        and attempts_used < max_attempts
        and http_status not in ("400", "401", "403")
        and not any(isinstance(it, dict) and isinstance(it.get("error"), dict) for it in items)
        and _rem_timeout(0) >= 20
        # A stalled stream that produced no answer is retried too: Gemini Web
        # leaves the connection open after a failed turn, like the web UI's
        # "Redo" button.
        and (not timed_out or not str(summary.get("display_text") or summary.get("text") or "").strip())
        and (canned_err or not str(summary.get("text") or summary.get("display_text") or "").strip())
    ):
        attempts_used += 1
        backoff = min(4.0, 2.0 ** (attempts_used - 2))
        if cancel_event is not None:
            cancel_event.wait(backoff)
        else:
            time.sleep(backoff)
        if cancel_event is not None and cancel_event.is_set():
            break
        _relay_pacing_wait(account_id=eff_acct, base_dir=base_dir, cancel_event=cancel_event)
        sg_url, sg_hdrs, sg_body = _build_sg_request(local_state)
        http_status, body_text, items, timed_out, stderr_text, cancelled = _run_stream_with_disconnect_retry(
            _stream_generate_http_callback,
            url=sg_url,
            headers=sg_hdrs,
            body=sg_body,
            timeout_fn=_rem_timeout,
            rem_fn=_rem_timeout,
            on_frame=on_frame,
            cancel_event=cancel_event,
        )
        _relay_note_request_end(account_id=eff_acct, base_dir=base_dir)
        items = _decode_items()
        summary = _summarize_items(items)
        canned_err = _mark_canned(summary)

    elapsed = round(time.monotonic() - started, 3)
    has_curl_err = bool(stderr_text and (not items or _TRANSIENT_DISCONNECT_RE.search(stderr_text)))
    has_unmarked_stream_ok = (
        not http_status
        and not stderr_text
        and not canned_err
        and bool(str(summary.get("display_text") or summary.get("text") or "").strip())
    )
    ok = (
        ((http_status == "200") or has_unmarked_stream_ok)
        and not timed_out
        and not cancelled
        and not summary.get("errors")
        and not has_curl_err
    )
    cur_mode_cat = str(meta.get("mode_cat_enum") or "")
    err_blob = " ".join(
        str(e.get("message") or e) for e in (summary.get("errors") or [])
    ) + " " + str(stderr_text or "")
    context_limit_hit = bool(_CONTEXT_LIMIT_ERR_RE.search(err_blob))
    if (
        not ok
        and not cancelled
        and not timed_out
        and not context_limit_hit
        and _allow_canned_fallback
        and _rem_timeout(0) >= (35 if canned_err else 20)
    ):
        if cur_mode_cat != "MODE_CATEGORY_AUTO" and http_status not in ("401", "403"):
            return _stream_gemini_turn_unlocked(
                prompt=prompt,
                state=local_state,
                cookie_str=eff_cookie,
                model="auto",
                mode_id="",
                effort=effort,
                conversation_id=conversation_id if leaf_reconciled else orig_conversation_id,
                parent_request_id=parent_request_id if leaf_reconciled else orig_parent_request_id,
                parent_response_id=parent_response_id if leaf_reconciled else orig_parent_response_id,
                relay_id=relay_id,
                dm=dm,
                timeout=_rem_timeout(15),
                allow_unauth=allow_unauth,
                on_frame=on_frame,
                cancel_event=cancel_event,
                account_id=eff_acct,
                base_dir=base_dir,
                workspace_path=workspace_path,
                max_turns=max_turns,
                max_chars=max_chars,
                cdp_max_uses=cdp_max_uses,
                _allow_canned_fallback=False,
                _force_cdp_check=_force_cdp_check,
                _pre_cdp_checked=True,
                _allow_cdp_recovery=can_cdp_recover,
                _cdp_retried=_cdp_retried,
                _deadline=deadline,
            )
        if canned_err and cur_mode_cat == "MODE_CATEGORY_AUTO":
            blind_res = _stream_gemini_turn_unlocked(
                prompt=prompt,
                state=local_state,
                cookie_str=eff_cookie,
                model=model or "auto",
                mode_id="",
                effort=effort,
                conversation_id="",
                parent_request_id="",
                parent_response_id="",
                relay_id=relay_id,
                dm=dm,
                timeout=_rem_timeout(15),
                allow_unauth=allow_unauth,
                on_frame=on_frame,
                cancel_event=cancel_event,
                account_id=eff_acct,
                base_dir=base_dir,
                workspace_path=workspace_path,
                max_turns=max_turns,
                max_chars=max_chars,
                cdp_max_uses=cdp_max_uses,
                _allow_canned_fallback=False,
                _force_cdp_check=_force_cdp_check,
                _pre_cdp_checked=True,
                _allow_cdp_recovery=can_cdp_recover,
                _cdp_retried=_cdp_retried,
                _skip_rotation=True,
                _deadline=deadline,
            )
            if not _is_canned_gemini_error(blind_res.get("summary") or {}):
                return blind_res
            # Fresh chat hit the same canned wall: fall through to the
            # handover rotation below instead of failing on a poisoned relay.

    if (
        not ok
        and not cancelled
        and not _cdp_retried
        and can_cdp_recover
        and _rem_timeout(0) >= 12
        and (http_status in ("401", "403") or not str(local_state.get("snlm0e") or "") or has_sg_auth_err)
    ):
        cdp_res = _recover_cdp_session_with_backoff(
            account_id=eff_acct,
            base_dir=base_dir,
            rem_fn=_rem_timeout,
            cancel_event=cancel_event,
        )
        if cdp_res.get("logged_in"):
            return _stream_gemini_turn_unlocked(
                prompt=prompt,
                state=None,
                cookie_str=None,
                model=model,
                mode_id=mode_id,
                effort=effort,
                conversation_id=conversation_id if leaf_reconciled else orig_conversation_id,
                parent_request_id=parent_request_id if leaf_reconciled else orig_parent_request_id,
                parent_response_id=parent_response_id if leaf_reconciled else orig_parent_response_id,
                relay_id=relay_id,
                dm=dm,
                timeout=_rem_timeout(15),
                allow_unauth=allow_unauth,
                on_frame=on_frame,
                cancel_event=cancel_event,
                account_id=eff_acct,
                base_dir=base_dir,
                workspace_path=workspace_path,
                max_turns=max_turns,
                max_chars=max_chars,
                cdp_max_uses=cdp_max_uses,
                _allow_canned_fallback=_allow_canned_fallback,
                _skip_rotation=_skip_rotation,
                _force_cdp_check=_force_cdp_check,
                _pre_cdp_checked=True,
                _allow_cdp_recovery=can_cdp_recover,
                _cdp_retried=True,
                _deadline=deadline,
            )

    if not _skip_rotation and not allow_unauth and (not os.environ.get("PYTEST_CURRENT_TEST") or _force_cdp_check):
        try:
            web_relay_store.record_cdp_relay_use(base_dir=base_dir, account_id=eff_acct)
        except Exception:
            pass

    if not ok and not _skip_rotation and relay_id and conversation_id and _rem_timeout(0) >= 15:
        err_blob = " ".join(
            str(e.get("message") or e) for e in (summary.get("errors") or [])
        ) + " " + str(stderr_text or "")
        if canned_err and not _CONTEXT_LIMIT_ERR_RE.search(err_blob):
            # Gemini Web keeps answering this conversation with canned error
            # text: abandon it with a handover summary and retry on a fresh chat.
            rel_cur = web_relay_store.load_relay(relay_id, base_dir, account_id=eff_acct)
            fb_sum = _synthesize_local_relay_summary(
                relay_id,
                rel_cur,
                rot_reason="canned_gemini_error",
                base_dir=base_dir,
                account_id=eff_acct,
            )
            web_relay_store.rotate_relay_session(
                relay_id,
                summary=fb_sum,
                reason="canned_gemini_error",
                base_dir=base_dir,
                account_id=eff_acct,
            )
            return _stream_gemini_turn_unlocked(
                prompt=prompt,
                state=local_state,
                cookie_str=eff_cookie,
                model=model,
                mode_id=mode_id,
                effort=effort,
                conversation_id="",
                parent_request_id="",
                parent_response_id="",
                relay_id=relay_id,
                dm=dm,
                timeout=_rem_timeout(15),
                allow_unauth=allow_unauth,
                on_frame=on_frame,
                cancel_event=cancel_event,
                account_id=eff_acct,
                base_dir=base_dir,
                workspace_path=workspace_path,
                max_turns=max_turns,
                max_chars=max_chars,
                _allow_canned_fallback=False,
                _pre_cdp_checked=True,
                _skip_rotation=True,
                _deadline=deadline,
            )
        if _CONTEXT_LIMIT_ERR_RE.search(err_blob):
            rel_cur = web_relay_store.load_relay(relay_id, base_dir, account_id=eff_acct)
            fb_sum = _synthesize_local_relay_summary(
                relay_id,
                rel_cur,
                rot_reason="upstream_context_limit",
                base_dir=base_dir,
                account_id=eff_acct,
            )
            web_relay_store.rotate_relay_session(
                relay_id,
                summary=fb_sum,
                reason="upstream_context_limit",
                base_dir=base_dir,
                account_id=eff_acct,
            )
            return _stream_gemini_turn_unlocked(
                prompt=prompt,
                state=local_state,
                cookie_str=eff_cookie,
                model=model,
                mode_id=mode_id,
                effort=effort,
                conversation_id="",
                parent_request_id="",
                parent_response_id="",
                relay_id=relay_id,
                dm=dm,
                timeout=_rem_timeout(15),
                allow_unauth=allow_unauth,
                on_frame=on_frame,
                cancel_event=cancel_event,
                account_id=eff_acct,
                base_dir=base_dir,
                workspace_path=workspace_path,
                max_turns=max_turns,
                max_chars=max_chars,
                _allow_canned_fallback=_allow_canned_fallback,
                _skip_rotation=True,
                _deadline=deadline,
            )

    cid_out = str(summary.get("conversationId") or conversation_id)
    req_out = str(summary.get("requestId") or "")
    resp_out = str(summary.get("responseId") or "")
    if ok and cid_out and req_out and resp_out:
        coords = {
            "conversation_id": cid_out,
            "parent_request_id": req_out,
            "parent_response_id": resp_out,
        }
        web_relay_store.update_state({"last_conversation": coords}, base_dir=base_dir, account_id=eff_acct)
        if relay_id:
            web_relay_store.save_relay(relay_id, coords, base_dir=base_dir, account_id=eff_acct)
            if ok and not _skip_rotation:
                out_len = len(str(summary.get("display_text") or summary.get("text") or ""))
                is_light_check = prompt.lstrip().startswith("[Mid-Task Check")
                web_relay_store.record_relay_turn(
                    relay_id,
                    prompt_chars=len(prompt or ""),
                    output_chars=out_len,
                    workspace_path=workspace_path,
                    count_turn=(not is_light_check),
                    base_dir=base_dir,
                    account_id=eff_acct,
                )

    prompts = summary.get("interactive_prompts") or []
    if cancelled:
        status_label = "cancelled"
    elif timed_out:
        status_label = "timed_out"
    elif web_relay_cards.has_blocking_prompt(prompts):
        status_label = "requires_input"
    elif ok:
        status_label = "completed"
    else:
        status_label = "failed"

    return {
        "ok": ok,
        "account_id": eff_acct,
        "status": status_label,
        "http_status": http_status,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "elapsed": elapsed,
        "stderr": stderr_text,
        "turn_id": turn_id,
        "meta": meta,
        "summary": summary,
    }


_ACTIVE_TASK_CONTROLS_LOCK = threading.Lock()
_ACTIVE_TASK_CANCELS: dict[str, threading.Event] = {}
_ACTIVE_TASK_CANCEL_STATUS: dict[str, str] = {}


def _execute_task_worker(
    task_id: str,
    *,
    prompt: str,
    model: str | None,
    mode_id: str | None,
    effort: str | None,
    conversation_id: str,
    parent_request_id: str,
    parent_response_id: str,
    relay_id: str,
    dm: bool,
    timeout: int,
    account_id: str | None = None,
    base_dir: Path | str | None,
    cancel_event: threading.Event | None = None,
    purpose: str = "",
    session_id: str = "",
) -> None:
    started = time.monotonic()
    eff_acct = (
        web_relay_store.validate_account_id(account_id)
        if account_id
        else web_relay_store.get_active_account_id(base_dir)
    )
    if not web_relay_store.is_account_auth_healthy(base_dir=base_dir, account_id=eff_acct):
        return {
            "ok": False,
            "account_id": eff_acct,
            "status": "failed",
            "http_status": "401",
            "timed_out": False,
            "cancelled": False,
            "elapsed": round(time.monotonic() - started, 3),
            "stderr": f"account_auth_unhealthy:{eff_acct}",
            "turn_id": str(uuid.uuid4()),
            "meta": {
                "mode_id": _map_model_to_sidecar(model, mode_id, "gemini-4-hydrogen"),
                "mode_cat_enum": "",
                "transport": "sidecar",
                "sidecar_unreachable": False,
                "auth_gated": True,
                "session_id": str(session_id or "").strip(),
                "gemini_cid": "",
                "sidecar_rollover": False,
                "sidecar_compressed": False,
            },
            "summary": {
                "conversationId": "",
                "requestId": "",
                "responseId": "",
                "phases": [],
                "thoughts": [],
                "status_updates": [],
                "text": "",
                "display_text": "",
                "interactive_prompts": [],
                "errors": [{"message": f"account_auth_unhealthy:{eff_acct}"}],
                "modelAttributionName": "",
                "resolvedModeCategory": "",
            },
        }
    acc_thoughts: list[str] = []
    acc_status: list[str] = []
    acc_phases: list[str] = []
    last_flush = 0.0

    def _on_frame(snap: dict[str, Any], _raw: dict[str, Any]) -> None:
        nonlocal last_flush
        for t in snap.get("thoughts") or []:
            if t not in acc_thoughts:
                acc_thoughts.append(t)
        for s in snap.get("status_updates") or []:
            if s not in acc_status:
                acc_status.append(s)
        p = snap.get("phase") or ""
        if p and (not acc_phases or acc_phases[-1] != p):
            acc_phases.append(p)
        now = time.monotonic()
        if (now - last_flush) >= 0.4 or p in TERMINAL_PHASES:
            last_flush = now
            patch: dict[str, Any] = {
                "phases": list(acc_phases),
                "thoughts": list(acc_thoughts),
                "status_updates": list(acc_status),
            }
            if snap.get("text"):
                patch["text"] = snap["text"]
                patch["display_text"] = web_relay_cards.extract_prompts_from_text(snap["text"])[0]
            for k_src, k_dst in (("conversationId", "conversation_id"), ("requestId", "request_id"), ("responseId", "response_id")):
                if snap.get(k_src):
                    patch[k_dst] = snap[k_src]
            web_relay_store.update_task(task_id, patch, base_dir=base_dir)

    own_cancel = cancel_event if cancel_event is not None else threading.Event()
    watchdog = threading.Timer(max(15.0, float(timeout) + 8.0), own_cancel.set)
    watchdog.daemon = True
    watchdog.start()
    try:
        res = stream_gemini_turn(
            prompt=prompt,
            model=model,
            mode_id=mode_id,
            effort=effort,
            conversation_id=conversation_id,
            parent_request_id=parent_request_id,
            parent_response_id=parent_response_id,
            relay_id=relay_id,
            dm=dm,
            timeout=timeout,
            on_frame=_on_frame,
            cancel_event=own_cancel,
            account_id=eff_acct,
            base_dir=base_dir,
            purpose=purpose,
            session_id=session_id,
        )
        if own_cancel.is_set() and str(res.get("status") or "") in ("cancelled", "failed", "timed_out"):
            with _ACTIVE_TASK_CONTROLS_LOCK:
                requested_status = _ACTIVE_TASK_CANCEL_STATUS.get(task_id, "")
            final_status = requested_status or "timed_out"
            res["status"] = final_status
            res["timed_out"] = final_status == "timed_out"
            res["cancelled"] = final_status == "cancelled"
        summary = res["summary"]
        out_txt = str(summary.get("display_text") or summary.get("text") or "")
        errs_list = summary.get("errors") or ([] if not res["stderr"] else [{"message": res["stderr"]}])
        usage_snap = web_relay_store.record_web_relay_usage(
            model=str(res["meta"].get("mode_cat_enum") or model or "auto"),
            status=str(res["status"] or "completed"),
            prompt_chars=len(prompt or ""),
            output_chars=len(out_txt),
            elapsed=float(res["elapsed"] or 0.0),
            http_status=str(res["http_status"] or ""),
            errors=errs_list,
            stderr=str(res["stderr"] or ""),
            text=out_txt,
            account_id=eff_acct,
            base_dir=base_dir,
        )
        web_relay_store.update_task(
            task_id,
            {
                "account_id": eff_acct,
                "status": res["status"],
                "http_status": res["http_status"],
                "timed_out": res["timed_out"],
                "cancelled": res["cancelled"],
                "elapsed": res["elapsed"],
                "conversation_id": summary.get("conversationId") or conversation_id,
                "request_id": summary.get("requestId") or "",
                "response_id": summary.get("responseId") or "",
                "model_display": normalize_mode_display(
                    summary.get("modelAttributionName") or res["meta"].get("mode_cat_enum") or ""
                ),
                "phases": summary.get("phases") or acc_phases,
                "thoughts": summary.get("thoughts") or acc_thoughts,
                "status_updates": summary.get("status_updates") or acc_status,
                "text": summary.get("text") or "",
                "display_text": out_txt,
                "interactive_prompts": summary.get("interactive_prompts") or [],
                "errors": errs_list,
                "quota_status": usage_snap.get("quota_status", "ok"),
                "sidecar_session_id": str(res["meta"].get("session_id") or session_id or ""),
                "sidecar_rollover": bool(res["meta"].get("sidecar_rollover")),
                "sidecar_compressed": bool(res["meta"].get("sidecar_compressed")),
                # Exact wire model string FrostByte sent (includes the resolved ``@think=N``
                # depth) so the dashboard/task shows the ACTUAL reasoning level requested -
                # the Gemini browser "Thinking level" toggle does not reflect batchexecute
                # requests, so this field is the ground-truth signal.
                "sent_model": str(res["meta"].get("mode_id") or ""),
            },
            base_dir=base_dir,
        )
    except Exception as exc:  # noqa: BLE001
        err_txt = str(exc)
        low_err = err_txt.lower()
        if "not logged in" in low_err or "missing snlm0e" in low_err:
            web_relay_store.update_state(
                {
                    "logged_in": False,
                    "snlm0e": "",
                    "graphql_xsrf": "",
                    "last_error": err_txt,
                },
                base_dir=base_dir,
                account_id=eff_acct,
            )
        usage_snap = web_relay_store.record_web_relay_usage(
            model=str(model or "auto"),
            status="failed",
            prompt_chars=len(prompt or ""),
            output_chars=0,
            elapsed=0.0,
            http_status="",
            errors=[{"message": err_txt}],
            stderr=err_txt,
            account_id=eff_acct,
            base_dir=base_dir,
        )
        web_relay_store.update_task(
            task_id,
            {
                "account_id": eff_acct,
                "status": "failed",
                "errors": [{"message": err_txt}],
                "quota_status": usage_snap.get("quota_status", "ok"),
            },
            base_dir=base_dir,
        )
    finally:
        watchdog.cancel()
        with _ACTIVE_TASK_CONTROLS_LOCK:
            _ACTIVE_TASK_CANCELS.pop(task_id, None)
            _ACTIVE_TASK_CANCEL_STATUS.pop(task_id, None)


def start_background_turn(
    *,
    prompt: str,
    model: str | None = None,
    mode_id: str | None = None,
    effort: str | None = None,
    conversation_id: str = "",
    parent_request_id: str = "",
    parent_response_id: str = "",
    relay_id: str = "",
    dm: bool = False,
    timeout: int = 180,
    collab_managed: bool = False,
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    purpose: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """Create a persistent task record and spawn a background worker thread."""
    started = time.monotonic()
    eff_acct = (
        web_relay_store.validate_account_id(account_id)
        if account_id
        else web_relay_store.get_active_account_id(base_dir)
    )
    if not web_relay_store.is_account_auth_healthy(base_dir=base_dir, account_id=eff_acct):
        return {
            "ok": False,
            "account_id": eff_acct,
            "status": "failed",
            "http_status": "401",
            "timed_out": False,
            "cancelled": False,
            "elapsed": round(time.monotonic() - started, 3),
            "stderr": f"account_auth_unhealthy:{eff_acct}",
            "turn_id": str(uuid.uuid4()),
            "meta": {
                "mode_id": _map_model_to_sidecar(model, mode_id, "gemini-4-hydrogen"),
                "mode_cat_enum": "",
                "transport": "sidecar",
                "sidecar_unreachable": False,
                "auth_gated": True,
                "session_id": str(session_id or "").strip(),
                "gemini_cid": "",
                "sidecar_rollover": False,
                "sidecar_compressed": False,
            },
            "summary": {
                "conversationId": "",
                "requestId": "",
                "responseId": "",
                "phases": [],
                "thoughts": [],
                "status_updates": [],
                "text": "",
                "display_text": "",
                "interactive_prompts": [],
                "errors": [{"message": f"account_auth_unhealthy:{eff_acct}"}],
                "modelAttributionName": "",
                "resolvedModeCategory": "",
            },
        }
    raw_model_norm = re.sub(r"[\s_]+", "-", str(model or "").strip().lower())
    if raw_model_norm in ("hydrogen-low", "4-hydrogen-low") and not (effort or "").strip():
        effort = "low"
        model = "fast"
    elif raw_model_norm in ("hydrogen", "4-hydrogen"):
        model = "fast"
    elif raw_model_norm in ("hydrogen-thinking", "4-hydrogen-thinking"):
        model = "fast"
        if not (effort or "").strip() or str(effort).strip().lower() == "auto":
            effort = "high"
    try:
        st_cap = web_relay_store.load_state(base_dir=base_dir, account_id=eff_acct)
        model, effort = web_relay_store.clamp_web_model_and_effort(model, effort, st_cap)
    except Exception:
        pass
    init_cid = conversation_id
    init_req = parent_request_id
    init_resp = parent_response_id
    if relay_id and not init_cid:
        rel = web_relay_store.load_relay(relay_id, base_dir, account_id=eff_acct)
        init_cid = str(rel.get("conversation_id") or "")
        init_req = init_req or str(rel.get("parent_request_id") or "")
        init_resp = init_resp or str(rel.get("parent_response_id") or "")

    task = web_relay_store.create_task(
        prompt=prompt,
        model=model,
        effort=effort,
        relay_id=relay_id,
        conversation_id=init_cid,
        parent_request_id=init_req,
        parent_response_id=init_resp,
        collab_managed=collab_managed,
        account_id=eff_acct,
        base_dir=base_dir,
        purpose=purpose,
    )
    tid = task["task_id"]
    cancel_event = threading.Event()
    with _ACTIVE_TASK_CONTROLS_LOCK:
        _ACTIVE_TASK_CANCELS[tid] = cancel_event
        _ACTIVE_TASK_CANCEL_STATUS.pop(tid, None)
    thread = threading.Thread(
        target=_execute_task_worker,
        kwargs={
            "task_id": tid,
            "prompt": prompt,
            "model": model,
            "mode_id": mode_id,
            "effort": effort,
            "conversation_id": conversation_id,
            "parent_request_id": parent_request_id,
            "parent_response_id": parent_response_id,
            "relay_id": relay_id,
            "dm": dm,
            "timeout": timeout,
            "account_id": eff_acct,
            "base_dir": base_dir,
            "cancel_event": cancel_event,
            "purpose": str(purpose or ""),
            "session_id": str(session_id or ""),
        },
        name=f"fb-web-{tid}",
        daemon=True,
    )
    thread.start()
    return task


def cancel_task(
    task_id: str,
    *,
    status: str = "cancelled",
    reason: str = "",
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Signal a running background task to stop and persist its terminal status."""
    tid = str(task_id or "").strip()
    if not tid:
        return None
    with _ACTIVE_TASK_CONTROLS_LOCK:
        ev = _ACTIVE_TASK_CANCELS.get(tid)
        if ev is not None:
            _ACTIVE_TASK_CANCEL_STATUS[tid] = status
    if ev is not None:
        ev.set()
    task = web_relay_store.load_task(tid, base_dir=base_dir)
    if not isinstance(task, dict):
        return None
    cur_status = str(task.get("status") or "")
    if cur_status == "completed":
        return task
    if cur_status == "running" or status == "timed_out":
        upd: dict[str, Any] = {
            "status": status,
            "errors": list(task.get("errors") or []) + ([{"message": reason}] if reason else []),
        }
        if status == "timed_out":
            upd["timed_out"] = True
        if status == "cancelled":
            upd["cancelled"] = True
        return web_relay_store.update_task(tid, upd, base_dir=base_dir)
    return task


def wait_for_task(
    task_id: str,
    wait_seconds: float = 0.0,
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Poll a task record up to ``wait_seconds`` until it leaves ``running``."""
    raw_mode = bool(getattr(_RAW_WORKER_POLL, "active", False))
    deadline = time.monotonic() + max(0.0, min(float(wait_seconds), 60.0))
    none_retries = 0
    tpath: Path | None = None
    try:
        tpath = web_relay_store.tasks_dir_path(base_dir) / f"{web_relay_store.validate_task_id(task_id)}.json"
    except Exception:
        tpath = None
    last_stat: tuple[int, int] | None = None
    last_task: dict[str, Any] | None = None
    while True:
        cur_stat: tuple[int, int] | None = None
        if tpath is not None:
            try:
                st = tpath.stat()
                cur_stat = (int(st.st_mtime_ns), int(st.st_size))
            except OSError:
                cur_stat = None
        if last_task is not None and cur_stat is not None and cur_stat == last_stat:
            task = last_task
        else:
            task = web_relay_store.load_task(task_id, base_dir=base_dir)
            if task is not None:
                last_stat = cur_stat
                last_task = task
        if task is None:
            if tpath is not None and tpath.is_file() and none_retries < 10 and time.monotonic() < deadline:
                none_retries += 1
                time.sleep(0.05)
                continue
            return None
        none_retries = 0
        task_status = str(task.get("status") or "")
        still_collab = (
            (not raw_mode)
            and bool(task.get("collab_managed"))
            and not bool(task.get("collab_done"))
            and task_status in ("running", "completed")
        )
        if task_status and task_status != "running" and not still_collab:
            return task
        if time.monotonic() >= deadline:
            if still_collab and task_status != "running":
                cur_phases = [p for p in (task.get("phases") or []) if p != "COMPLETED"]
                if not cur_phases:
                    cur_phases = ["STREAMING"]
                return {**task, "status": "running", "phases": cur_phases, "display_text": "", "text": ""}
            return task
        time.sleep(0.15)
