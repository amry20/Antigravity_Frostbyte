"""mitmproxy addon: intercept Gemini generateContent requests and serve a
frozen, summarized history prefix (see frostbyte.mitm_summarizer for the rules).

Run:
    mitmdump -s tools/mitm/frostbyte_mitm_addon.py --set confdir=%LOCALAPPDATA%\frostbyte\mitm
Point Antigravity at the proxy via HTTPS_PROXY / HTTP_PROXY env vars.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from mitmproxy import http

from frostbyte.mitm_summarizer import (
    DEFAULT_EXTEND_MIN,
    DEFAULT_EXTEND_MIN_CHARS,
    DEFAULT_MIN_CHARS,
    DEFAULT_MIN_MESSAGES,
    DEFAULT_RESPONSE_BUDGET,
    DEFAULT_TAIL_KEEP,
    FrozenPrefixStore,
    PrefixRewriter,
)

TARGET_HOSTS = {
    "generativelanguage.googleapis.com",
    "aiplatform.googleapis.com",
    "cloudcode-pa.googleapis.com",
    "daily-cloudcode-pa.googleapis.com",
    "aicode.googleapis.com",
}
# RPC paths that carry conversation history (Antigravity/CloudCode uses
# v1internal:generateContent / :streamGenerateContent on cloudcode-pa hosts).
CONTENT_PATH_HINTS = ("generatecontent", "sendmessage")


def _data_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA")
    base = Path(local_app) / "frostbyte" if local_app else Path.home() / ".local" / "share" / "frostbyte"
    return base / "mitm"


class FrostByteMitmAddon:
    def __init__(self) -> None:
        d = _data_dir()
        self.rewriter = PrefixRewriter(
            FrozenPrefixStore(d / "frozen_prefixes.json"),
            tail_keep=int(os.environ.get("FROSTBYTE_MITM_TAIL_KEEP", DEFAULT_TAIL_KEEP)),
            min_messages=int(os.environ.get("FROSTBYTE_MITM_MIN_MESSAGES", DEFAULT_MIN_MESSAGES)),
            min_chars=int(os.environ.get("FROSTBYTE_MITM_MIN_CHARS", DEFAULT_MIN_CHARS)),
            extend_min=int(os.environ.get("FROSTBYTE_MITM_EXTEND_MIN", DEFAULT_EXTEND_MIN)),
            extend_min_chars=int(os.environ.get("FROSTBYTE_MITM_EXTEND_MIN_CHARS", DEFAULT_EXTEND_MIN_CHARS)),
            response_budget=int(os.environ.get("FROSTBYTE_MITM_RESPONSE_BUDGET", DEFAULT_RESPONSE_BUDGET)),
        )
        self.ledger_path = d / "ledger.jsonl"
        self.stats = {
            "requests": 0,
            "rewritten": 0,
            "frozen_hits": 0,
            "raw_chars": 0,
            "out_chars": 0,
            "frozen_chars_saved": 0,
        }

    def _record(self, entry: dict) -> None:
        try:
            self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with self.ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _debug(self, flow: http.HTTPFlow, msg: str) -> None:
        try:
            dbg = _data_dir() / "debug.jsonl"
            dbg.parent.mkdir(parents=True, exist_ok=True)
            with dbg.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} {flow.request.method} {flow.request.pretty_host}{flow.request.path.split('?')[0][:60]} :: {msg}\n")
        except OSError:
            pass

    def requestheaders(self, flow: http.HTTPFlow) -> None:
        """Log every request host+path for diagnostics (small, append-only)."""
        try:
            seen = _data_dir() / "seen_paths.jsonl"
            seen.parent.mkdir(parents=True, exist_ok=True)
            with seen.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} {flow.request.method} {flow.request.pretty_host}{flow.request.path.split('?')[0]}\n")
        except OSError:
            pass

    def request(self, flow: http.HTTPFlow) -> None:
        host = flow.request.pretty_host
        if host not in TARGET_HOSTS:
            return
        path = flow.request.path
        path_lower = path.lower()
        if not any(hint in path_lower for hint in CONTENT_PATH_HINTS):
            return
        ctype = flow.request.headers.get("content-type", "")
        self._debug(flow, f"matched host+path ctype={ctype!r} len={len(flow.request.raw_content)}")
        if "json" not in ctype.lower():
            return
        try:
            body = json.loads(flow.request.get_text())
        except (ValueError, UnicodeDecodeError) as e:
            self._debug(flow, f"json parse failed: {e}")
            return
        if not isinstance(body, dict):
            self._debug(flow, f"body not dict: {type(body)}")
            return
        self._debug(flow, f"body keys: {sorted(body.keys())[:15]}")
        # Antigravity/CloudCode wraps the payload under `request` (per 9router
        # src/mitm: format detection via body.request.contents); Gemini API
        # puts contents at top level. Support both.
        wrapper = body.get("request") if isinstance(body.get("request"), dict) else body
        contents = wrapper.get("contents")
        req_bytes = len(flow.request.raw_content)
        self._debug(flow, f"wrapper={'request' if wrapper is not body else 'top'} contents={type(contents).__name__} n={len(contents) if isinstance(contents, list) else '-'} bytes={req_bytes}")
        if not isinstance(contents, list) or not contents:
            return

        result = self.rewriter.apply(contents)
        if result.get("skipped"):
            self._debug(flow, f"skipped (n={result.get('messages')}, bytes={req_bytes})")
            return

        self.stats["requests"] += 1
        raw_chars, out_chars = result["raw_chars"], result["out_chars"]
        prefix_saved_chars = int(result.get("prefix_saved_chars", 0))
        if result["fresh"] or result["extended"]:
            self.stats["rewritten"] += 1
            self.stats["raw_chars"] += raw_chars
            self.stats["out_chars"] += out_chars
        else:
            self.stats["frozen_hits"] += 1
            self.stats["frozen_chars_saved"] += prefix_saved_chars

        self._record({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": host,
            "path": path.split("?")[0],
            "messages": result["messages"],
            "boundary": result["boundary"],
            "fresh": result["fresh"],
            "extended": result["extended"],
            "raw_chars": raw_chars,
            "out_chars": out_chars,
            "prefix_saved_chars": prefix_saved_chars,
        })
        wrapper["contents"] = result["contents"]
        flow.request.set_text(json.dumps(body, ensure_ascii=False, separators=(",", ":")))
        flow.metadata["frostbyte_mitm"] = True


addons = [FrostByteMitmAddon()]
