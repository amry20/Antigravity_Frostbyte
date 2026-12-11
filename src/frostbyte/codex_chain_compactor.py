"""Active chain-reset compaction & small-GPT background summarizer for Codex sessions.

Codex (OpenAI Responses WS/HTTP) frequently sends only ``previous_response_id`` plus
1-2 delta items per turn, keeping the growing conversation history on OpenAI's server.
This module shadows the per-thread transcript across delta turns + ``response.output``
items, pre-warms an informative summary using a small GPT model in the background, and
actively resets the stateful chain (clearing ``previous_response_id``, rotating
``prompt_cache_key``, restoring ``instructions``/``tools``, and injecting the summary +
a balanced recent tail) once token, turn, or idle thresholds are crossed.
"""

from __future__ import annotations

import copy
import inspect
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .codex_adapter import parse_codex_request
from .epoch_compactor import build_compaction_pair

CHAIN_COMPACT_MARKER = "[FROSTBYTE_CHAIN_COMPACT]"
CHAIN_STATE_FILENAME = "codex_chain_state.json"
MAX_TRACKED_CHAINS = 32
MAX_TRANSCRIPT_ITEMS = 600
MAX_ITEM_TEXT_FOR_LLM = 2400
MAX_LLM_DIGEST_CHARS = 64_000

_CALL_ITEM_TYPES = frozenset({"function_call", "custom_tool_call", "local_shell_call"})
_OUTPUT_ITEM_TYPES = frozenset({"function_call_output", "custom_tool_call_output", "local_shell_call_output"})
_HARNESS_PREFIXES = (
    "<permissions instructions>",
    "<collaboration_mode>",
    "<user_instructions>",
    "<skills_instructions>",
    "<environment_context>",
    "<multi_agent_role>",
    "<multi_agent_mode>",
    "<codex_apps_client_time_context>",
    "<apps_instructions>",
    "<personality>",
    "<INSTRUCTIONS>",
    "# AGENTS.md instructions",
)
_STRIP_WS_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "accept-encoding",
        "connection",
        "upgrade",
        "sec-websocket-key",
        "sec-websocket-version",
        "sec-websocket-extensions",
        "sec-websocket-protocol",
    }
)
_SMALL_GPT_FALLBACKS = ("gpt-6-luna", "gpt-5.4-mini", "gpt-5.1-codex-mini", "gpt-4.1-mini")
_UNSUPPORTED_MODELS_LOCK = threading.Lock()
_UNSUPPORTED_MODELS_BY_HOST: dict[str, set[str]] = {}


def _call_llm_summarizer(
    fn: Callable[..., tuple[str, str, dict[str, int]]],
    *,
    items: list[dict[str, Any]],
    prior_summary: str,
    upstream_url: str,
    headers: dict[str, str],
    summary_model: str,
    budget: int,
    timeout_sec: float,
    active_model: str = "",
    on_debug: Callable[[str], None] | None = None,
) -> tuple[str, str, dict[str, int]]:
    """Invoke *fn* cleanly, passing optional kwargs only if its signature accepts them."""
    kwargs: dict[str, Any] = {
        "items": items,
        "prior_summary": prior_summary,
        "upstream_url": upstream_url,
        "headers": headers,
        "summary_model": summary_model,
        "budget": budget,
        "timeout_sec": timeout_sec,
    }
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if accepts_var_kw or "active_model" in params:
            kwargs["active_model"] = active_model
        if accepts_var_kw or "on_debug" in params:
            kwargs["on_debug"] = on_debug
    except (ValueError, TypeError):
        pass
    return fn(**kwargs)

_COMPACT_SYSTEM_PROMPT = (
    "You are an expert coding-session context compactor. Produce a dense, factual, "
    "high-signal handoff summary so a coding agent can seamlessly resume work on a "
    "fresh session without losing state or re-reading files. Do NOT over-compress into "
    "vague one-liners; use the character budget effectively for verified technical details:\n"
    "1. User goals, constraints & active task status\n"
    "2. Root causes, diagnostic findings, exact errors, and key metrics/numbers\n"
    "3. Exact files/symbols read, created, edited, or deleted (with concrete before -> after behavior)\n"
    "4. Commands/tests run and exact pass/fail counts, exit codes, or live verification status\n"
    "5. Architectural & design decisions (with rationale) and user preferences\n"
    "6. Open tasks, blockers, and exact next steps\n"
    "Use structured markdown headings/bullets, invent nothing, and stay strictly under the requested character budget."
)


def _item_text(item: dict[str, Any]) -> str:
    """Extract plain text from a Codex Responses item."""
    if not isinstance(item, dict):
        return ""
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for p in content:
            if isinstance(p, dict):
                t = p.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
            elif isinstance(p, str) and p:
                parts.append(p)
        return "\n".join(parts)
    text = item.get("text")
    return text if isinstance(text, str) else ""


def is_codex_leading_harness_item(item: Any) -> bool:
    """Return True if *item* is a static leading Codex developer/harness setup block."""
    if not isinstance(item, dict):
        return False
    itype = str(item.get("type") or "message").strip().lower()
    if itype == "additional_tools":
        return True
    if itype not in {"", "message"}:
        return False
    role = str(item.get("role") or "").strip().lower()
    if role == "developer":
        return True
    if role == "user":
        txt = _item_text(item).lstrip()
        return any(txt.startswith(p) for p in _HARNESS_PREFIXES)
    return False


def is_codex_user_turn_item(item: Any) -> bool:
    """Return True if *item* is an actual user prompt (excluding harness wrappers and compact summaries)."""
    if not isinstance(item, dict):
        return False
    itype = str(item.get("type") or "message").strip().lower()
    if itype not in {"", "message"}:
        return False
    role = str(item.get("role") or "").strip().lower()
    if role != "user":
        return False
    txt = _item_text(item).lstrip()
    if not txt or txt.startswith(CHAIN_COMPACT_MARKER) or txt.startswith("[FROSTBYTE_"):
        return False
    return not any(txt.startswith(p) for p in _HARNESS_PREFIXES)


def _is_uuid_like(val: str) -> bool:
    parts = val.strip().split("-")
    return len(val.strip()) == 36 and len(parts) == 5 and all(len(p) == n for p, n in zip(parts, (8, 4, 4, 4, 12)))


def rotate_prompt_cache_key(orig_key: str, epoch: int) -> str:
    """Derive a deterministic per-epoch ``prompt_cache_key`` preserving UUID format when applicable."""
    base = (orig_key or "").strip()
    if epoch <= 0 or not base:
        return base
    if _is_uuid_like(base):
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{base}:fb-epoch:{epoch}"))
    return f"{base}-fb{epoch}"


def extract_codex_call_ids(items: list[Any]) -> tuple[set[str], set[str]]:
    """Return ``(call_ids, output_call_ids)`` across Codex Responses items."""
    calls: set[str] = set()
    outputs: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        itype = str(it.get("type") or "").strip().lower()
        cid = str(it.get("call_id") or it.get("id") or "").strip()
        if not cid:
            continue
        if itype in _CALL_ITEM_TYPES:
            calls.add(cid)
        elif itype in _OUTPUT_ITEM_TYPES:
            outputs.add(cid)
    return calls, outputs


def find_codex_tail_split(
    transcript: list[dict[str, Any]],
    incoming_input: list[dict[str, Any]],
    *,
    keep_recent_turns: int = 4,
    min_compact_items: int = 4,
    min_compact_chars: int = 12_000,
) -> int:
    """Pick a safe split index in *transcript* where ``tail + incoming_input`` has no orphan tool outputs.

    Returns ``0`` if no safe, worthwhile split exists.
    """
    n = len(transcript)
    if n < min_compact_items + 1:
        return 0

    keep = max(1, int(keep_recent_turns))
    inc_calls, inc_outputs = extract_codex_call_ids(incoming_input)
    unresolved_inc = inc_outputs - inc_calls

    # Collect candidate split indices from newest to oldest that satisfy call-id closure.
    balanced_splits: list[int] = []
    for idx in range(n, 0, -1):
        tail = transcript[idx:]
        tail_calls, tail_outputs = extract_codex_call_ids(tail)
        # Every output in tail + incoming must have its matching call inside tail (or incoming).
        needed_calls = (tail_outputs | unresolved_inc) - tail_calls
        if needed_calls:
            continue
        # Also avoid splitting immediately before an output whose call is in prefix.
        if idx < n:
            head_calls, head_outputs = extract_codex_call_ids(transcript[:idx])
            if (head_calls - head_outputs) & (tail_outputs | inc_outputs):
                continue
        balanced_splits.append(idx)

    if not balanced_splits:
        return 0

    # Filter splits that actually compact enough history.
    worthwhile: list[int] = []
    for idx in balanced_splits:
        if idx < min_compact_items:
            continue
        head_chars = sum(len(json.dumps(it, ensure_ascii=False, separators=(",", ":"))) for it in transcript[:idx])
        if head_chars >= min_compact_chars:
            worthwhile.append(idx)

    if not worthwhile:
        return 0

    # Prefer a split right at a user-turn boundary keeping `keep` recent user turns.
    user_boundaries = [
        idx
        for idx in worthwhile
        if idx < n and is_codex_user_turn_item(transcript[idx])
    ]
    if user_boundaries:
        # `worthwhile` is ordered descending (largest idx = smallest tail).
        if len(user_boundaries) >= keep:
            return user_boundaries[keep - 1]
        return user_boundaries[-1]

    # Single long tool-loop fallback: keep at least the last ~4-8 items verbatim if available.
    for idx in worthwhile:
        if (n - idx) >= min(6, max(2, n // 4)):
            return idx
    return worthwhile[0]


def render_transcript_for_llm(
    items: list[dict[str, Any]],
    *,
    prior_summary: str = "",
    max_chars: int = MAX_LLM_DIGEST_CHARS,
) -> str:
    """Render Codex transcript items into a compact, readable digest for small-GPT summarization."""
    lines: list[str] = []
    if prior_summary:
        lines.append("=== PRIOR COMPACTED SUMMARY ===")
        lines.append(prior_summary[:8000])
        lines.append("=== SUBSEQUENT TURNS ===")

    for it in items:
        if not isinstance(it, dict):
            continue
        itype = str(it.get("type") or "message").strip().lower()
        if itype == "reasoning":
            continue
        if itype in {"", "message"}:
            role = str(it.get("role") or "user").upper()
            txt = _item_text(it).strip()
            if not txt or txt.startswith(CHAIN_COMPACT_MARKER):
                continue
            if len(txt) > MAX_ITEM_TEXT_FOR_LLM:
                txt = f"{txt[:1400]}\n...[truncated {len(txt) - 2300}c]...\n{txt[-900:]}"
            lines.append(f"[{role}] {txt}")
        elif itype in _CALL_ITEM_TYPES:
            name = str(it.get("name") or itype)
            args = it.get("arguments") if "arguments" in it else it.get("input") or it.get("action") or ""
            args_s = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            if len(args_s) > 800:
                args_s = args_s[:650] + "..." + args_s[-120:]
            lines.append(f"[TOOL_CALL {name}] {args_s}")
        elif itype in _OUTPUT_ITEM_TYPES:
            cid = str(it.get("call_id") or "")[:16]
            out = it.get("output")
            out_s = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
            if len(out_s) > 1200:
                out_s = f"{out_s[:750]}\n...[truncated {len(out_s) - 1150}c]...\n{out_s[-400:]}"
            lines.append(f"[TOOL_OUT {cid}] {out_s}")

    joined = "\n".join(lines)
    if len(joined) > max_chars:
        half = max_chars // 2 - 40
        joined = f"{joined[:half]}\n\n...[middle transcript omitted]...\n\n{joined[-half:]}"
    return joined


def build_deterministic_codex_summary(
    items: list[dict[str, Any]],
    *,
    prior_summary: str = "",
    budget: int = 8_000,
) -> str:
    """Build a structured deterministic summary reusing FrostByte's ``epoch_compactor``."""
    parsed_wrapper, _ = parse_codex_request({"input": items}, "responses")
    contents = parsed_wrapper.get("contents") or [] if isinstance(parsed_wrapper, dict) else []
    if contents:
        pair, _stats = build_compaction_pair(
            contents,
            budget=max(1_500, budget - 120),
            single_user_message=True,
            prior_summary=prior_summary or None,
            raw_segment=contents,
        )
        if pair and isinstance(pair[0], dict):
            parts = pair[0].get("parts") or []
            text = "\n".join(
                str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("text")
            ).strip()
            if text:
                return f"{CHAIN_COMPACT_MARKER}\n{text}"[:budget]
    digest = render_transcript_for_llm(items, prior_summary=prior_summary, max_chars=max(1_500, budget - 120))
    return f"{CHAIN_COMPACT_MARKER}\n{digest}"[:budget]


def parse_codex_sse_or_json_text(raw_bytes: bytes) -> tuple[str, dict[str, int]]:
    """Extract assistant text and token usage from an OpenAI Responses SSE or JSON payload."""
    text_raw = raw_bytes.decode("utf-8", errors="replace").strip()
    usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
    if not text_raw:
        return "", usage

    def _extract_from_resp_obj(resp_obj: dict[str, Any]) -> str:
        u = resp_obj.get("usage")
        if isinstance(u, dict):
            usage["input_tokens"] = int(u.get("input_tokens") or 0)
            usage["output_tokens"] = int(u.get("output_tokens") or 0)
        out_items = resp_obj.get("output")
        if isinstance(out_items, list):
            chunks: list[str] = []
            for it in out_items:
                if not isinstance(it, dict):
                    continue
                if str(it.get("type") or "").lower() == "message":
                    t = _item_text(it)
                    if t:
                        chunks.append(t)
            if chunks:
                return "\n".join(chunks).strip()
        ot = resp_obj.get("output_text")
        return ot.strip() if isinstance(ot, str) else ""

    if text_raw.startswith("{"):
        try:
            obj = json.loads(text_raw)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else obj
            return _extract_from_resp_obj(resp_obj), usage

    deltas: list[str] = []
    final_text = ""
    for line in text_raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("data:"):
            s = s[5:].strip()
        if not s or s == "[DONE]" or not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "").lower()
        if ev_type == "response.output_text.delta" and isinstance(ev.get("delta"), str):
            deltas.append(ev["delta"])
        elif ev_type in {"response.completed", "response.done"} and isinstance(ev.get("response"), dict):
            final_text = _extract_from_resp_obj(ev["response"]) or final_text
    return (final_text or "".join(deltas)).strip(), usage


def summarize_codex_transcript_via_llm(
    *,
    items: list[dict[str, Any]],
    prior_summary: str,
    upstream_url: str,
    headers: dict[str, str],
    summary_model: str = "gpt-6-luna",
    budget: int = 8_000,
    timeout_sec: float = 20.0,
    active_model: str = "",
    on_debug: Callable[[str], None] | None = None,
) -> tuple[str, str, dict[str, int]]:
    """Call a small GPT model via the live Codex endpoint to produce an informative summary.

    Returns ``(summary_text, used_model, usage_dict)``. Returns empty summary on failure.
    """
    if not upstream_url or not headers:
        return "", "", {}
    digest = render_transcript_for_llm(items, prior_summary=prior_summary, max_chars=MAX_LLM_DIGEST_CHARS)
    if not digest.strip():
        return "", "", {}

    target_url = upstream_url
    if target_url.startswith("wss://"):
        target_url = "https://" + target_url[6:]
    elif target_url.startswith("ws://"):
        target_url = "http://" + target_url[5:]

    host_key = (urllib.parse.urlsplit(target_url).hostname or "").lower()

    fwd_headers = {
        k: v
        for k, v in headers.items()
        if k.lower() not in _STRIP_WS_HEADERS
    }
    fwd_headers["Content-Type"] = "application/json"
    fwd_headers["Accept"] = "text/event-stream"

    user_prompt = (
        f"Compact the following coding session history into a rich handoff summary "
        f"(strictly <= {max(1500, budget - 160)} characters):\n\n{digest}"
    )

    with _UNSUPPORTED_MODELS_LOCK:
        unsupported = set(_UNSUPPORTED_MODELS_BY_HOST.get(host_key, ()))

    raw_candidates: list[str] = []
    for m in (summary_model, *_SMALL_GPT_FALLBACKS, active_model):
        ms = str(m or "").strip()
        if ms and ms not in raw_candidates:
            raw_candidates.append(ms)
    candidates = [m for m in raw_candidates if m not in unsupported]
    if not candidates and raw_candidates:
        candidates = [raw_candidates[-1]]

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for model_cand in candidates:
        payload = {
            "model": model_cand,
            "instructions": _COMPACT_SYSTEM_PROMPT,
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": user_prompt}],
                }
            ],
            "store": False,
            "stream": True,
            "reasoning": {"effort": "low"},
        }
        try:
            req = urllib.request.Request(
                target_url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=fwd_headers,
                method="POST",
            )
            with opener.open(req, timeout=timeout_sec) as resp:
                raw_bytes = resp.read()
            text, usage = parse_codex_sse_or_json_text(raw_bytes)
            if text and len(text) >= 40:
                if not text.lstrip().startswith(CHAIN_COMPACT_MARKER):
                    text = f"{CHAIN_COMPACT_MARKER} (model={model_cand})\n{text}"
                return text[:budget], model_cand, usage
            if on_debug:
                on_debug(f"CODEX-CHAIN-LLM short/empty response model={model_cand} chars={len(text)}")
        except urllib.error.HTTPError as exc:
            err_snippet = ""
            try:
                err_snippet = exc.read(240).decode("utf-8", errors="replace").replace("\n", " ").strip()
            except Exception:
                pass
            if on_debug:
                on_debug(f"CODEX-CHAIN-LLM http={exc.code} model={model_cand} err={err_snippet[:160]}")
            if exc.code in {400, 404, 422}:
                if host_key and (
                    exc.code in {404, 422}
                    or "model" in err_snippet.lower()
                    or "not supported" in err_snippet.lower()
                    or "model_not_found" in err_snippet.lower()
                ):
                    with _UNSUPPORTED_MODELS_LOCK:
                        _UNSUPPORTED_MODELS_BY_HOST.setdefault(host_key, set()).add(model_cand)
                continue
            return "", "", {}
        except Exception as exc:
            if on_debug:
                on_debug(f"CODEX-CHAIN-LLM exc model={model_cand} err={type(exc).__name__}: {exc}")
            return "", "", {}
    return "", "", {}


def _sanitize_transcript_item(item: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    itype = str(item.get("type") or "message").strip().lower()
    if itype == "reasoning":
        return None
    return copy.deepcopy(item)


@dataclass
class CodexChainState:
    """Shadow transcript and chain-reset state for a single Codex thread."""

    session_pin_key: str
    orig_prompt_cache_key: str = ""
    active_epoch: int = 0
    model: str = ""
    instructions: str = ""
    tools: list[Any] = field(default_factory=list)
    leading_context_items: list[dict[str, Any]] = field(default_factory=list)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    delta_turns: int = 0
    last_prompt_tokens: int = 0
    last_response_id: str = ""
    last_response_wall: float = 0.0
    prior_summary: str = ""
    pending_summary: dict[str, Any] | None = None
    summary_inflight: bool = False
    reset_count: int = 0
    total_tokens_saved_est: int = 0
    last_touched: float = field(default_factory=time.time)
    last_headers: dict[str, str] = field(default_factory=dict, repr=False)
    last_upstream_url: str = field(default="", repr=False)

    def to_persisted_dict(self) -> dict[str, Any]:
        return {
            "session_pin_key": self.session_pin_key,
            "orig_prompt_cache_key": self.orig_prompt_cache_key,
            "active_epoch": self.active_epoch,
            "model": self.model,
            "instructions": self.instructions,
            "tools": self.tools,
            "leading_context_items": self.leading_context_items,
            "transcript": self.transcript[-MAX_TRANSCRIPT_ITEMS:],
            "delta_turns": self.delta_turns,
            "last_prompt_tokens": self.last_prompt_tokens,
            "last_response_id": self.last_response_id,
            "last_response_wall": self.last_response_wall,
            "prior_summary": self.prior_summary,
            "pending_summary": self.pending_summary,
            "reset_count": self.reset_count,
            "total_tokens_saved_est": self.total_tokens_saved_est,
            "last_touched": self.last_touched,
        }

    @classmethod
    def from_persisted_dict(cls, raw: dict[str, Any]) -> CodexChainState:
        return cls(
            session_pin_key=str(raw.get("session_pin_key") or ""),
            orig_prompt_cache_key=str(raw.get("orig_prompt_cache_key") or ""),
            active_epoch=int(raw.get("active_epoch") or 0),
            model=str(raw.get("model") or ""),
            instructions=str(raw.get("instructions") or ""),
            tools=list(raw.get("tools") or []),
            leading_context_items=list(raw.get("leading_context_items") or []),
            transcript=list(raw.get("transcript") or [])[-MAX_TRANSCRIPT_ITEMS:],
            delta_turns=int(raw.get("delta_turns") or 0),
            last_prompt_tokens=int(raw.get("last_prompt_tokens") or 0),
            last_response_id=str(raw.get("last_response_id") or ""),
            last_response_wall=float(raw.get("last_response_wall") or 0.0),
            prior_summary=str(raw.get("prior_summary") or ""),
            pending_summary=raw.get("pending_summary") if isinstance(raw.get("pending_summary"), dict) else None,
            reset_count=int(raw.get("reset_count") or 0),
            total_tokens_saved_est=int(raw.get("total_tokens_saved_est") or 0),
            last_touched=float(raw.get("last_touched") or time.time()),
        )


class CodexChainManager:
    """Thread-safe manager tracking Codex stateful chains and executing active resets."""

    def __init__(
        self,
        mitm_dir: Path | None = None,
        *,
        enabled: bool = True,
        token_threshold: int = 120_000,
        min_delta_turns: int = 24,
        idle_sec: float = 660.0,
        keep_recent_turns: int = 4,
        summary_model: str = "gpt-6-luna",
        llm_enabled: bool = True,
        summary_budget: int = 8_000,
        llm_timeout_sec: float = 20.0,
        llm_summarizer: Callable[..., tuple[str, str, dict[str, int]]] | None = None,
        on_debug: Callable[[str], None] | None = None,
        on_llm_usage: Callable[[str, dict[str, int]], None] | None = None,
    ) -> None:
        self.mitm_dir = Path(mitm_dir) if mitm_dir is not None else None
        self.state_path = (self.mitm_dir / CHAIN_STATE_FILENAME) if self.mitm_dir is not None else None
        self.enabled = bool(enabled)
        self.token_threshold = max(20_000, int(token_threshold))
        self.min_delta_turns = max(4, int(min_delta_turns))
        self.idle_sec = max(0.0, float(idle_sec))
        self.keep_recent_turns = max(1, int(keep_recent_turns))
        self.summary_model = (summary_model or "gpt-6-luna").strip()
        self.llm_enabled = bool(llm_enabled)
        self.summary_budget = max(2_000, int(summary_budget))
        self.llm_timeout_sec = max(3.0, float(llm_timeout_sec))
        self._llm_summarizer = llm_summarizer or summarize_codex_transcript_via_llm
        self._on_debug = on_debug
        self._on_llm_usage = on_llm_usage
        self._lock = threading.Lock()
        self._states: dict[str, CodexChainState] = {}
        self._load()

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.is_file():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        for key, val in raw.items():
            if isinstance(val, dict) and key:
                st = CodexChainState.from_persisted_dict(val)
                st.session_pin_key = key
                self._states[key] = st

    def _save_locked(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            data = {k: v.to_persisted_dict() for k, v in self._states.items()}
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception:
            pass

    def _get_or_create_locked(self, session_pin_key: str) -> CodexChainState:
        st = self._states.get(session_pin_key)
        if st is None:
            if len(self._states) >= MAX_TRACKED_CHAINS:
                oldest = min(self._states.items(), key=lambda kv: kv[1].last_touched)[0]
                self._states.pop(oldest, None)
            st = CodexChainState(session_pin_key=session_pin_key)
            self._states[session_pin_key] = st
        st.last_touched = time.time()
        return st

    def _maybe_start_prewarm_locked(self, state: CodexChainState) -> None:
        if not self.enabled or not self.llm_enabled or state.summary_inflight:
            return
        if not state.last_upstream_url or not state.last_headers:
            return
        prewarm_tokens = int(self.token_threshold * 0.75)
        prewarm_turns = max(4, int(self.min_delta_turns * 0.75))
        if state.last_prompt_tokens < prewarm_tokens and state.delta_turns < prewarm_turns:
            return

        split_idx = find_codex_tail_split(
            state.transcript,
            [],
            keep_recent_turns=self.keep_recent_turns,
        )
        if split_idx <= 0:
            return
        if state.pending_summary and int(state.pending_summary.get("upto_idx", 0)) >= split_idx - 2:
            return

        items_snapshot = copy.deepcopy(state.transcript[:split_idx])
        prior_summary = state.prior_summary
        upstream_url = state.last_upstream_url
        headers = dict(state.last_headers)
        active_model = state.model
        pin_key = state.session_pin_key
        state.summary_inflight = True

        def _worker() -> None:
            try:
                text, used_model, usage = _call_llm_summarizer(
                    self._llm_summarizer,
                    items=items_snapshot,
                    prior_summary=prior_summary,
                    upstream_url=upstream_url,
                    headers=headers,
                    summary_model=self.summary_model,
                    budget=self.summary_budget,
                    timeout_sec=self.llm_timeout_sec,
                    active_model=active_model,
                    on_debug=self._on_debug,
                )
                with self._lock:
                    cur = self._states.get(pin_key)
                    if cur is not None:
                        cur.summary_inflight = False
                        if text:
                            cur.pending_summary = {
                                "upto_idx": split_idx,
                                "text": text,
                                "model": used_model,
                                "generated_at": time.time(),
                                "tokens": int(usage.get("output_tokens") or 0),
                            }
                            self._save_locked()
                if self._on_debug:
                    if text:
                        self._on_debug(
                            f"CODEX-CHAIN-PREWARM pin={pin_key[:24]} upto={split_idx} "
                            f"model={used_model} chars={len(text)}"
                        )
                    else:
                        self._on_debug(
                            f"CODEX-CHAIN-PREWARM failed pin={pin_key[:24]} upto={split_idx} "
                            f"model={self.summary_model}"
                        )
                if usage and self._on_llm_usage:
                    self._on_llm_usage(used_model or self.summary_model, usage)
            except Exception as exc:
                with self._lock:
                    cur = self._states.get(pin_key)
                    if cur is not None:
                        cur.summary_inflight = False
                if self._on_debug:
                    self._on_debug(f"CODEX-CHAIN-PREWARM err={exc}")

        threading.Thread(target=_worker, name=f"codex-compact-{pin_key[:12]}", daemon=True).start()

    def stats_snapshot(self) -> dict[str, Any]:
        """Return lightweight summary metrics for dashboard telemetry."""
        with self._lock:
            active_chains = len(self._states)
            total_resets = sum(st.reset_count for st in self._states.values())
            max_epoch = max((st.active_epoch for st in self._states.values()), default=0)
            prewarmed = sum(1 for st in self._states.values() if st.pending_summary)
            return {
                "enabled": self.enabled,
                "active_chains": active_chains,
                "total_resets": total_resets,
                "max_epoch": max_epoch,
                "prewarmed_summaries": prewarmed,
                "token_threshold": self.token_threshold,
                "summary_model": self.summary_model,
            }

    def rollback_failed_reset(self, session_pin_key: str) -> None:
        """Roll back epoch bump if upstream rejected the reset request."""
        if not session_pin_key:
            return
        with self._lock:
            state = self._states.get(session_pin_key)
            if state is not None and state.active_epoch > 0:
                state.active_epoch = max(0, state.active_epoch - 1)
                self._save_locked()

    def process_outgoing_request(
        self,
        *,
        body: dict[str, Any],
        session_pin_key: str,
        codex_incremental: bool,
        is_prewarm: bool,
        upstream_url: str = "",
        headers: dict[str, str] | None = None,
        idle_seconds: float | None = None,
        allow_reset: bool = True,
    ) -> dict[str, Any]:
        """Update shadow state from outgoing Codex request and execute chain reset if triggered.

        Mutates *body* in place when rotating ``prompt_cache_key`` or resetting the chain.
        Returns metadata ``{"reset": bool, "cache_key_rotated": bool, ...}``.
        """
        meta: dict[str, Any] = {
            "reset": False,
            "cache_key_rotated": False,
            "epoch": 0,
            "summary_mode": "",
            "prev_tokens": 0,
            "split_idx": 0,
            "transcript_len": 0,
        }
        if not session_pin_key or not isinstance(body, dict):
            return meta

        raw_input = body.get("input") if isinstance(body.get("input"), list) else []
        raw_key = str(body.get("prompt_cache_key") or "").strip()
        prev_resp_id = str(body.get("previous_response_id") or "").strip()

        need_sync_llm = False
        sync_llm_ctx: dict[str, Any] = {}
        with self._lock:
            state = self._get_or_create_locked(session_pin_key)
            if raw_key and not state.orig_prompt_cache_key:
                state.orig_prompt_cache_key = raw_key
            if isinstance(body.get("model"), str) and body["model"].strip():
                state.model = body["model"].strip()
            if isinstance(body.get("instructions"), str) and body["instructions"].strip():
                state.instructions = body["instructions"]
            if isinstance(body.get("tools"), list) and body["tools"]:
                state.tools = copy.deepcopy(body["tools"])
            if upstream_url:
                state.last_upstream_url = upstream_url
            if headers:
                state.last_headers = dict(headers)

            if is_prewarm:
                self._save_locked()
                return meta

            if not codex_incremental:
                # Full-history request: split leading harness items vs conversational items.
                head_end = 0
                while head_end < len(raw_input) and is_codex_leading_harness_item(raw_input[head_end]):
                    head_end += 1
                if head_end > 0:
                    state.leading_context_items = [
                        copy.deepcopy(it) for it in raw_input[:head_end] if isinstance(it, dict)
                    ]
                conv_items = [
                    san
                    for it in raw_input[head_end:]
                    if (san := _sanitize_transcript_item(it)) is not None
                ]
                is_true_full_seed = (
                    not prev_resp_id
                    or head_end > 0
                    or not state.transcript
                    or len(conv_items) >= len(state.transcript)
                )
                if conv_items:
                    if is_true_full_seed:
                        state.transcript = conv_items[-MAX_TRANSCRIPT_ITEMS:]
                        state.delta_turns = 0
                    else:
                        state.transcript.extend(conv_items)
                        if len(state.transcript) > MAX_TRANSCRIPT_ITEMS:
                            state.transcript = state.transcript[-MAX_TRANSCRIPT_ITEMS:]
                        state.delta_turns += 1
                if not prev_resp_id:
                    # Client itself started a brand-new chain.
                    state.active_epoch = 0
                    state.prior_summary = ""
                    state.pending_summary = None
                meta["epoch"] = state.active_epoch
                meta["transcript_len"] = len(state.transcript)
                self._maybe_start_prewarm_locked(state)
                self._save_locked()
                return meta

            # Incremental delta turn (`previous_response_id` set).
            incoming_sanitized = [
                san
                for it in raw_input
                if (san := _sanitize_transcript_item(it)) is not None
            ]

            trigger_reason = ""
            if self.enabled and allow_reset and prev_resp_id:
                if state.last_prompt_tokens >= self.token_threshold:
                    trigger_reason = f"tokens={state.last_prompt_tokens}>={self.token_threshold}"
                elif state.delta_turns >= self.min_delta_turns and len(state.transcript) >= 8:
                    trigger_reason = f"delta_turns={state.delta_turns}>={self.min_delta_turns}"
                elif (
                    idle_seconds is not None
                    and self.idle_sec > 0
                    and idle_seconds >= self.idle_sec
                    and (state.last_prompt_tokens >= 30_000 or state.delta_turns >= 6)
                ):
                    trigger_reason = f"idle={idle_seconds:.0f}s>={self.idle_sec:.0f}s"

            has_harness_context = bool(
                state.leading_context_items
                or state.instructions
                or state.tools
                or (isinstance(body.get("instructions"), str) and body["instructions"].strip())
                or body.get("tools")
            )
            split_idx = 0
            if trigger_reason and has_harness_context:
                split_idx = find_codex_tail_split(
                    state.transcript,
                    incoming_sanitized,
                    keep_recent_turns=self.keep_recent_turns,
                )

            if split_idx > 0:
                older_items = state.transcript[:split_idx]
                summary_text = ""
                summary_mode = "deterministic"

                pending = state.pending_summary
                eff_url = upstream_url or state.last_upstream_url
                eff_headers = dict(headers or state.last_headers)
                can_sync_llm = bool(self.llm_enabled and eff_url and eff_headers)

                if pending and isinstance(pending.get("text"), str) and pending["text"].strip():
                    upto_idx = int(pending.get("upto_idx") or 0)
                    if upto_idx >= split_idx:
                        summary_text = pending["text"].strip()
                        summary_mode = f"llm({pending.get('model') or self.summary_model})"
                    elif 0 < upto_idx < split_idx:
                        gap_items = older_items[upto_idx:]
                        if len(gap_items) >= 4 and can_sync_llm:
                            need_sync_llm = True
                            sync_llm_ctx = {
                                "items": copy.deepcopy(gap_items),
                                "prior_summary": pending["text"].strip(),
                                "upstream_url": eff_url,
                                "headers": eff_headers,
                                "active_model": state.model,
                                "expected_epoch": state.active_epoch,
                                "split_idx": split_idx,
                                "trigger_reason": trigger_reason,
                            }
                        else:
                            summary_text = build_deterministic_codex_summary(
                                gap_items,
                                prior_summary=pending["text"].strip(),
                                budget=self.summary_budget,
                            )
                            summary_mode = f"llm({pending.get('model') or self.summary_model})+delta"

                if not summary_text and not need_sync_llm:
                    if can_sync_llm:
                        need_sync_llm = True
                        sync_llm_ctx = {
                            "items": copy.deepcopy(older_items),
                            "prior_summary": state.prior_summary,
                            "upstream_url": eff_url,
                            "headers": eff_headers,
                            "active_model": state.model,
                            "expected_epoch": state.active_epoch,
                            "split_idx": split_idx,
                            "trigger_reason": trigger_reason,
                        }
                    else:
                        summary_text = build_deterministic_codex_summary(
                            older_items,
                            prior_summary=state.prior_summary,
                            budget=self.summary_budget,
                        )
                        summary_mode = "deterministic"

                if not need_sync_llm:
                    self._apply_chain_reset_locked(
                        state=state,
                        body=body,
                        raw_input=raw_input,
                        incoming_sanitized=incoming_sanitized,
                        split_idx=split_idx,
                        summary_text=summary_text,
                        summary_mode=summary_mode,
                        trigger_reason=trigger_reason,
                        meta=meta,
                    )
                    return meta
            else:
                # No reset on this turn: keep prompt_cache_key aligned to the active epoch,
                # append delta items, and pre-warm background LLM summary if approaching threshold.
                if state.active_epoch > 0 and prev_resp_id and state.orig_prompt_cache_key:
                    body["prompt_cache_key"] = rotate_prompt_cache_key(state.orig_prompt_cache_key, state.active_epoch)
                    meta["cache_key_rotated"] = True

                if incoming_sanitized:
                    state.transcript.extend(incoming_sanitized)
                    if len(state.transcript) > MAX_TRANSCRIPT_ITEMS:
                        state.transcript = state.transcript[-MAX_TRANSCRIPT_ITEMS:]
                state.delta_turns += 1
                meta["epoch"] = state.active_epoch
                meta["transcript_len"] = len(state.transcript)
                self._maybe_start_prewarm_locked(state)
                self._save_locked()
                return meta

        # Synchronous LLM summarization outside self._lock (3-4s latency acceptable on reset).
        t0 = time.monotonic()
        llm_text, used_model, llm_usage = _call_llm_summarizer(
            self._llm_summarizer,
            items=sync_llm_ctx["items"],
            prior_summary=sync_llm_ctx["prior_summary"],
            upstream_url=sync_llm_ctx["upstream_url"],
            headers=sync_llm_ctx["headers"],
            summary_model=self.summary_model,
            budget=self.summary_budget,
            timeout_sec=self.llm_timeout_sec,
            active_model=sync_llm_ctx["active_model"],
            on_debug=self._on_debug,
        )
        dt = time.monotonic() - t0
        if llm_usage and self._on_llm_usage:
            self._on_llm_usage(used_model or self.summary_model, llm_usage)
        if self._on_debug:
            if llm_text:
                self._on_debug(
                    f"CODEX-CHAIN-SYNC-LLM pin={session_pin_key[:24]} "
                    f"model={used_model or self.summary_model} chars={len(llm_text)} dt={dt:.2f}s"
                )
            else:
                self._on_debug(
                    f"CODEX-CHAIN-SYNC-LLM fallback=deterministic pin={session_pin_key[:24]} dt={dt:.2f}s"
                )

        with self._lock:
            state = self._get_or_create_locked(session_pin_key)
            eff_split_idx = min(int(sync_llm_ctx["split_idx"]), len(state.transcript))
            if eff_split_idx <= 0:
                return meta
            older_items = state.transcript[:eff_split_idx]
            if llm_text and llm_text.strip():
                summary_text = llm_text.strip()
                summary_mode = f"llm-sync({used_model or self.summary_model})"
            else:
                pending = state.pending_summary
                if pending and isinstance(pending.get("text"), str) and pending["text"].strip():
                    upto_idx = int(pending.get("upto_idx") or 0)
                    if upto_idx >= eff_split_idx:
                        summary_text = pending["text"].strip()
                        summary_mode = f"llm({pending.get('model') or self.summary_model})"
                    else:
                        summary_text = build_deterministic_codex_summary(
                            older_items[upto_idx:] if upto_idx > 0 else older_items,
                            prior_summary=pending["text"].strip(),
                            budget=self.summary_budget,
                        )
                        summary_mode = f"llm({pending.get('model') or self.summary_model})+delta"
                else:
                    summary_text = build_deterministic_codex_summary(
                        older_items,
                        prior_summary=state.prior_summary,
                        budget=self.summary_budget,
                    )
                    summary_mode = "deterministic"

            self._apply_chain_reset_locked(
                state=state,
                body=body,
                raw_input=raw_input,
                incoming_sanitized=incoming_sanitized,
                split_idx=eff_split_idx,
                summary_text=summary_text,
                summary_mode=summary_mode,
                trigger_reason=str(sync_llm_ctx["trigger_reason"]),
                meta=meta,
            )
            return meta

    def _apply_chain_reset_locked(
        self,
        *,
        state: CodexChainState,
        body: dict[str, Any],
        raw_input: list[Any],
        incoming_sanitized: list[dict[str, Any]],
        split_idx: int,
        summary_text: str,
        summary_mode: str,
        trigger_reason: str,
        meta: dict[str, Any],
    ) -> None:
        """Apply chain reset mutation to *body* and *state* while holding ``self._lock``."""
        tail_items = state.transcript[split_idx:]
        summary_item = {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": summary_text}],
        }

        body.pop("previous_response_id", None)
        state.active_epoch += 1
        state.reset_count += 1
        if state.orig_prompt_cache_key:
            new_cache_key = rotate_prompt_cache_key(state.orig_prompt_cache_key, state.active_epoch)
            body["prompt_cache_key"] = new_cache_key
            meta["cache_key_rotated"] = True

        if (not isinstance(body.get("instructions"), str) or not body["instructions"].strip()) and state.instructions:
            body["instructions"] = state.instructions
        if not body.get("tools") and state.tools:
            body["tools"] = copy.deepcopy(state.tools)

        new_input: list[dict[str, Any]] = []
        if state.leading_context_items:
            new_input.extend(copy.deepcopy(state.leading_context_items))
        new_input.append(summary_item)
        new_input.extend(copy.deepcopy(tail_items))
        new_input.extend(copy.deepcopy(raw_input))
        body["input"] = new_input

        prev_tokens = state.last_prompt_tokens
        state.prior_summary = summary_text
        state.pending_summary = None
        state.transcript = [summary_item] + copy.deepcopy(tail_items) + copy.deepcopy(incoming_sanitized)
        state.delta_turns = 0
        state.last_prompt_tokens = 0

        meta.update(
            {
                "reset": True,
                "epoch": state.active_epoch,
                "summary_mode": summary_mode,
                "prev_tokens": prev_tokens,
                "split_idx": split_idx,
                "transcript_len": len(state.transcript),
                "trigger_reason": trigger_reason,
            }
        )
        self._save_locked()

    def observe_response(
        self,
        *,
        session_pin_key: str,
        response_id: str,
        prompt_tokens: int,
        output_items: list[dict[str, Any]] | None,
        is_prewarm: bool = False,
    ) -> None:
        """Record completed server output items and token count into the thread's shadow transcript."""
        if not session_pin_key or is_prewarm:
            return
        with self._lock:
            state = self._get_or_create_locked(session_pin_key)
            if response_id and response_id == state.last_response_id:
                if prompt_tokens > state.last_prompt_tokens:
                    state.last_prompt_tokens = int(prompt_tokens)
                self._save_locked()
                return
            if response_id:
                state.last_response_id = response_id
            if prompt_tokens > 0:
                state.last_prompt_tokens = int(prompt_tokens)
            state.last_response_wall = time.time()
            if isinstance(output_items, list) and output_items:
                for it in output_items:
                    san = _sanitize_transcript_item(it)
                    if san is not None:
                        state.transcript.append(san)
                if len(state.transcript) > MAX_TRANSCRIPT_ITEMS:
                    state.transcript = state.transcript[-MAX_TRANSCRIPT_ITEMS:]
            self._maybe_start_prewarm_locked(state)
            self._save_locked()
