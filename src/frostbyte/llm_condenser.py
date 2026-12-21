"""Optional Level 2 semantic condenser using Gemini Flash with Level 1 fallback."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Callable

from .condenser import CondenseResult, _format_with_header, condense

_SYSTEM_INSTRUCTION = (
    "You condense CLI/tool outputs for a coding agent to save context tokens. "
    "STRICT RULES: "
    "1) Preserve EVERY error message, stack trace location (file:line), exit code, warning, and numeric count/summary (e.g. test pass/fail counts). "
    "2) Do not invent facts or commands. "
    "3) Keep output concise and factual in plain text."
)


def _default_gemini_call(
    *,
    api_key: str,
    model: str,
    prompt: str,
    timeout_seconds: float,
) -> str:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={api_key}"
    )
    gen_cfg: dict[str, Any] = {"temperature": 0.0, "maxOutputTokens": 1024}
    if "2.5" in model or "2-5" in model:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
    payload = {
        "systemInstruction": {"parts": [{"text": _SYSTEM_INSTRUCTION}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    candidates = data.get("candidates") or []
    if not candidates:
        raise ValueError("No candidates returned by Gemini API")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
    if not text:
        raise ValueError("Empty summary returned by Gemini API")
    return text


def condense_with_optional_llm(
    text: str,
    *,
    cmd: str = "",
    max_bytes: int = 2048,
    safe_max_bytes: int = 32768,
    llm_enabled: bool = False,
    llm_min_bytes: int = 8192,
    llm_timeout_seconds: float = 3.0,
    llm_model: str = "gemini-2.5-flash",
    api_key: str | None = None,
    transport: Callable[..., str] | None = None,
) -> CondenseResult:
    """Run Level 1 deterministic condenser, optionally refining via LLM for large outputs."""
    level1 = condense(text, max_bytes=max_bytes, safe_max_bytes=safe_max_bytes)
    if level1.strategy.startswith("safe_mode"):
        return level1
    raw_bytes = level1.raw_bytes

    key = api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")
    if not llm_enabled or not key or raw_bytes < llm_min_bytes:
        return level1

    # Cap input sent to LLM (head + tail so trailing errors/exit codes aren't lost)
    sample = text if len(text) <= 24000 else (text[:12000] + "\n...[middle trimmed]...\n" + text[-12000:])
    prompt = f"Command: {cmd or '(unknown)'}\n\nRaw output:\n{sample}"
    caller = transport or _default_gemini_call
    try:
        summary = caller(
            api_key=key,
            model=llm_model,
            prompt=prompt,
            timeout_seconds=llm_timeout_seconds,
        ).strip()
    except (OSError, urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError):
        return level1

    if not summary:
        return level1

    final_text, out_bytes, est_saved = _format_with_header(summary, raw_bytes)
    # Only accept LLM summary if it is strictly smaller than raw and reasonably bounded
    if out_bytes >= raw_bytes or out_bytes > max_bytes * 2:
        return level1

    return CondenseResult(
        text=final_text,
        raw_bytes=raw_bytes,
        out_bytes=out_bytes,
        raw_lines=level1.raw_lines,
        out_lines=len(final_text.splitlines()),
        omitted_lines=max(0, level1.raw_lines - len(summary.splitlines())),
        est_tokens_saved=est_saved,
        strategy="llm_flash",
        condensed=True,
    )
