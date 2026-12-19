"""Debate provider adapters for FrostByte Thinking Engineers.

Each provider performs ONE one-shot turn for a single actor and returns a parsed
DebateTurn (or a provider_error that the arbiter maps to `abstain`, never `accept`).
The loop, scheduling, and state transitions are owned by `debate_engine` / the
blackboard, not by any provider process.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import collab_blackboard

# Round 10 (2026-12-20): the web relay is off the critical path. Benchmark v2
# proved the relay's pro tier too unreliable to complete Quality Mode debates
# (B complete 3/10), so the reviewer/challenger/idea roles now run on a native
# Antigravity flash model (not lite) via the helper endpoint. Spike evidence:
# "gemini-3.5-flash" is deprecated server-side ("no longer available, switch
# to Gemini 3.7 Flash") and 3.6/3.7/3.8-flash 404 on this endpoint, while
# "gemini-3-flash" answers in ~1s with modelVersion confirmed. The model is
# env-configurable so a future flash id is a config change, not a code change.
# Rollback: FROSTBYTE_DEBATE_BACKEND=web_relay restores the relay provider.
DEFAULT_DEBATE_FLASH_MODEL = "gemini-3-flash"


def debate_backend() -> str:
    raw = str(os.environ.get("FROSTBYTE_DEBATE_BACKEND") or "").strip().lower()
    return "web_relay" if raw in ("web_relay", "relay", "web") else "native_flash"


def debate_flash_model() -> str:
    return (
        str(os.environ.get("FROSTBYTE_DEBATE_FLASH_MODEL") or "").strip()
        or DEFAULT_DEBATE_FLASH_MODEL
    )


def debate_flash_timeout_sec() -> float:
    try:
        return max(10.0, float(os.environ.get("FROSTBYTE_DEBATE_FLASH_TIMEOUT_SEC") or 90))
    except (TypeError, ValueError):
        return 90.0


def debate_flash_max_tokens() -> int:
    try:
        return max(1024, int(os.environ.get("FROSTBYTE_DEBATE_FLASH_MAX_TOKENS") or 8192))
    except (TypeError, ValueError):
        return 8192


def debate_flash_thinking_level() -> str:
    lvl = str(os.environ.get("FROSTBYTE_DEBATE_FLASH_THINKING") or "HIGH").strip().upper()
    return lvl if lvl in ("MINIMAL", "LOW", "MEDIUM", "HIGH") else "HIGH"


@dataclass
class DebateTurnResult:
    ok: bool
    provider: str = ""
    turn: dict[str, Any] | None = None
    error: str = ""
    latency_ms: int = 0
    session_meta: dict[str, Any] | None = None


class DebateProvider:
    """Interface: run one actor turn for the given prompt and return a DebateTurn."""

    name = "base"

    def run_turn(self, prompt: str, *, actor: str = "", packet: dict[str, Any] | None = None) -> DebateTurnResult:
        raise NotImplementedError


def _parse_turn_result(provider: str, raw: Any, *, actor: str, latency_ms: int = 0) -> DebateTurnResult:
    parsed = collab_blackboard.extract_debate_turn(raw)
    if parsed is None:
        # A bare NEEDS_CONTEXT reply (no JSON) from the remote Reviewer is a
        # valid context request, not a malformed turn: synthesize a
        # need_context turn so the engine's local broker can fulfill it.
        if actor == "web_relay":
            from . import smart_router

            text = raw if isinstance(raw, str) else str(raw or "")
            m = smart_router._NEEDS_CONTEXT_REPLY_RE.search(text)
            if m:
                req = " ".join((m.group(0) or "").split())[:500]
                return DebateTurnResult(
                    ok=True,
                    provider=provider,
                    turn={
                        "schema": collab_blackboard.DEBATE_TURN_SCHEMA,
                        "actor": actor,
                        "stance": "need_context",
                        "summary": req,
                        "reasoning": [req],
                    },
                    latency_ms=latency_ms,
                )
        return DebateTurnResult(
            ok=False,
            provider=provider,
            error="provider_malformed_or_empty",
            latency_ms=latency_ms,
        )
    norm = collab_blackboard.normalize_debate_turn(parsed)
    if not norm.get("actor") and actor:
        norm["actor"] = actor
    if not norm.get("schema"):
        norm["schema"] = collab_blackboard.DEBATE_TURN_SCHEMA
    return DebateTurnResult(ok=True, provider=provider, turn=norm, latency_ms=latency_ms)


class HelperDebateProvider(DebateProvider):
    """Fact-check / context actor backed by the native Antigravity helper model."""

    name = "helper"

    def __init__(
        self,
        *,
        mitm_dir: Path | str | None = None,
        timeout_sec: float | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        thinking_level: str | None = None,
    ):
        self.mitm_dir = Path(mitm_dir) if mitm_dir is not None else None
        self.timeout_sec = timeout_sec
        # None -> retriever default (flash-lite). Debate/idea roles pass the
        # native flash model explicitly; routing stays lean.
        self.model = model
        self.max_tokens = max(256, int(max_tokens))
        self.thinking_level = thinking_level

    def run_turn(self, prompt: str, *, actor: str = "helper", packet: dict[str, Any] | None = None) -> DebateTurnResult:
        import time

        from . import smart_router, state_store

        mitm_dir = self.mitm_dir
        if mitm_dir is None:
            try:
                mitm_dir = state_store.resolve_mitm_dir()
            except Exception:
                mitm_dir = None
        t0 = time.monotonic()
        try:
            timeout = self.timeout_sec if self.timeout_sec is not None else max(
                4.0, getattr(smart_router, "DEFAULT_HELPER_TIMEOUT_SEC", 2.8) * 3.0
            )
            err: dict[str, str] = {}
            res = smart_router.call_helper_llm_json(
                prompt,
                mitm_dir=mitm_dir,
                timeout_sec=timeout,
                helper_model=self.model
                or getattr(smart_router, "DEFAULT_HELPER_CONTEXT_MODEL", "gemini-3.5-flash-lite"),
                max_tokens=self.max_tokens,
                response_schema=None,
                error_out=err,
                thinking_level=self.thinking_level,
            )
        except Exception as exc:
            return DebateTurnResult(
                ok=False,
                provider=self.name,
                error=f"helper_exception:{type(exc).__name__}",
                latency_ms=int((time.monotonic() - t0) * 1000),
            )
        latency_ms = int((time.monotonic() - t0) * 1000)
        if not isinstance(res, dict):
            return DebateTurnResult(
                ok=False,
                provider=self.name,
                error=f"helper_provider_error:{err.get('error') or 'unknown'}",
                latency_ms=latency_ms,
            )
        return _parse_turn_result(self.name, res, actor=actor, latency_ms=latency_ms)


class WebRelayDebateProvider(DebateProvider):
    """Proposer/challenger actor backed by the Gemini Web Relay session."""

    name = "web_relay"

    def __init__(
        self,
        *,
        relay_dir: Path | str | None = None,
        relay_id: str = "",
        model: str = "fast",
        effort: str = "low",
        timeout_sec: int = 180,
        max_retries: int = 3,
        retry_intervals: tuple[float, ...] = (1.0, 1.5, 2.0),
    ):
        self.relay_dir = Path(relay_dir) if relay_dir is not None else None
        self.relay_id = relay_id
        self.model = model
        self.effort = effort
        self.timeout_sec = int(timeout_sec)
        self.max_retries = max(0, int(max_retries))
        self.retry_intervals = tuple(float(x) for x in retry_intervals) if retry_intervals else (1.0, 1.5, 2.0)

    def run_turn(self, prompt: str, *, actor: str = "web_relay", packet: dict[str, Any] | None = None) -> DebateTurnResult:
        import time

        from . import smart_router, web_relay_client, web_relay_store

        t0 = time.monotonic()
        relay_dir = self.relay_dir
        if relay_dir is None:
            try:
                relay_dir = web_relay_store.resolve_web_relay_dir()
            except Exception:
                relay_dir = None
        relay_id = self.relay_id
        if not relay_id and isinstance(packet, dict):
            relay_id = str(packet.get("relay_id") or packet.get("session_key") or "").strip()
        pkt_board = packet.get("board") if isinstance(packet, dict) and isinstance(packet.get("board"), dict) else {}
        sidecar_session_id = str(
            (packet or {}).get("debate_sidecar_session_id")
            or pkt_board.get("debate_sidecar_session_id")
            or ""
        ).strip()

        max_attempts = 1 + self.max_retries
        deadline = t0 + max(15.0, float(self.timeout_sec))
        last_error = "web_relay_failed"

        for attempt in range(max_attempts):
            if attempt > 0:
                rem = deadline - time.monotonic()
                if rem <= 1.0:
                    break
                delay = min(self.retry_intervals[min(attempt - 1, len(self.retry_intervals) - 1)], max(0.0, rem - 1.0))
                if delay > 0:
                    time.sleep(delay)
                try:
                    acct_id = web_relay_store.get_active_account_id(relay_dir)
                    web_relay_client._recover_cdp_session_with_backoff(
                        account_id=acct_id,
                        base_dir=relay_dir,
                        rem_fn=lambda min_s=0: max(int(min_s), int(deadline - time.monotonic())),
                        max_attempts=1,
                    )
                except Exception:
                    pass
                if deadline - time.monotonic() <= 1.0:
                    break

            attempt_timeout = max(5, int(deadline - time.monotonic()))
            try:
                task = web_relay_client.start_background_turn(
                    prompt=prompt,
                    model=self.model,
                    effort=self.effort,
                    relay_id=relay_id,
                    timeout=attempt_timeout,
                    base_dir=relay_dir,
                    session_id=sidecar_session_id,
                )
                task_id = str(task.get("task_id") or "")
                if not task_id:
                    last_error = "web_relay_no_task_id"
                    continue
                done = smart_router._wait_until_terminal(task_id, timeout_s=attempt_timeout, base_dir=relay_dir)
            except Exception as exc:
                last_error = f"web_relay_exception:{type(exc).__name__}"
                continue

            if not isinstance(done, dict):
                last_error = "web_relay_missing"
                continue
            status = str(done.get("status") or "")
            if status != "completed":
                if status == "running" and task_id:
                    try:
                        web_relay_client.cancel_task(
                            task_id,
                            status="timed_out",
                            reason="Debate attempt timed out",
                            base_dir=relay_dir,
                        )
                    except Exception:
                        pass
                last_error = f"web_relay_{status or 'failed'}"
                continue
            text = str(done.get("display_text") or done.get("text") or "").strip()
            if not text:
                last_error = "web_relay_empty"
                continue
            if web_relay_client.is_canned_gemini_error_text(text):
                last_error = "web_relay_canned_error"
                continue
            latency_ms = int((time.monotonic() - t0) * 1000)
            parsed_res = _parse_turn_result(self.name, text, actor=actor, latency_ms=latency_ms)
            parsed_res.session_meta = {
                "sidecar_session_id": str(done.get("sidecar_session_id") or sidecar_session_id or ""),
                "gemini_cid": str(done.get("conversation_id") or ""),
                "rollover": bool(done.get("sidecar_rollover")),
                "compressed": bool(done.get("sidecar_compressed")),
            }
            return parsed_res

        return DebateTurnResult(
            ok=False,
            provider=self.name,
            error=last_error,
            latency_ms=int((time.monotonic() - t0) * 1000),
        )


class NativeFlashDebateProvider(HelperDebateProvider):
    """Reviewer/challenger/idea actor on native Antigravity flash (not lite).

    Occupies the legacy "web_relay" actor slot so board votes, blind analysis
    and consensus logic are unchanged; only the transport/model changed.
    """

    name = "native_flash"

    def __init__(self, *, mitm_dir: Path | str | None = None, timeout_sec: float | None = None):
        super().__init__(
            mitm_dir=mitm_dir,
            timeout_sec=timeout_sec if timeout_sec is not None else debate_flash_timeout_sec(),
            model=debate_flash_model(),
            max_tokens=debate_flash_max_tokens(),
            thinking_level=debate_flash_thinking_level(),
        )


# Round 14 (2026-12-20): bridge escalation. Native flash variance is the
# remaining quality bottleneck (aggregate v5+v6 B-A +0.70 at 2.17x), so the
# synthesis/challenger roles may escalate to the stronger Gemini web model
# behind the local gemini-web-bridge-cli OpenAI adapter (127.0.0.1:18765).
# Blind/plan stay native flash for cost. Default stays native: the bridge is
# an explicit opt-in (FROSTBYTE_SYNTH_BACKEND=bridge) with native fallback,
# never a hard dependency. The bridge token is read from env or the bridge
# secrets file at call time and is never logged or returned in metadata.
DEFAULT_BRIDGE_MODEL = "gemini-4-neon-medium"
DEFAULT_BRIDGE_URL = "http://127.0.0.1:18765/v1"
DEFAULT_BRIDGE_SECRETS = r"D:\gemini-web-bridge-cli\secrets.json"
_CONTEXT_FOOTER_RE = re.compile(r"\n*> \[Context:.*$", re.S)


def synth_backend() -> str:
    raw = str(os.environ.get("FROSTBYTE_SYNTH_BACKEND") or "").strip().lower()
    if raw in ("bridge", "web_bridge", "gemini_web"):
        return "bridge"
    if raw in ("api", "openai", "openai_compatible"):
        return "api"
    return "native"


def bridge_model() -> str:
    return str(os.environ.get("FROSTBYTE_BRIDGE_MODEL") or "").strip() or DEFAULT_BRIDGE_MODEL


def bridge_timeout_sec() -> float:
    try:
        return max(30.0, float(os.environ.get("FROSTBYTE_BRIDGE_TIMEOUT_SEC") or 180))
    except (TypeError, ValueError):
        return 180.0


def _bridge_token() -> str:
    tok = str(os.environ.get("FROSTBYTE_BRIDGE_TOKEN") or "").strip()
    if tok:
        return tok
    path = Path(str(os.environ.get("FROSTBYTE_BRIDGE_SECRETS") or DEFAULT_BRIDGE_SECRETS))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ""

    def find(obj: Any) -> str:
        if isinstance(obj, dict):
            for key, val in obj.items():
                if isinstance(val, str) and val and ("token" in key.lower() or "api_key" in key.lower()):
                    return val
                found = find(val)
                if found:
                    return found
        return ""

    return find(data)


def bridge_chat(prompt: str, *, model: str | None = None, timeout_sec: float | None = None,
                new_chat: bool = True, opener: Any = None) -> tuple[str, dict[str, Any]]:
    """One bridge chat completion. Returns (text, meta); text empty on failure.

    meta carries latency/model/error only -- never the token. A fresh web
    chat per call (x_new_chat) prevents cross-task session contamination,
    which the round-14 spike confirmed happens in the shared chat.
    """
    model = model or bridge_model()
    timeout = timeout_sec if timeout_sec is not None else bridge_timeout_sec()
    base = str(os.environ.get("FROSTBYTE_BRIDGE_URL") or DEFAULT_BRIDGE_URL).rstrip("/")
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "stream": False, "x_new_chat": bool(new_chat)}
    headers = {"Content-Type": "application/json"}
    tok = _bridge_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(f"{base}/chat/completions",
                                 data=json.dumps(body).encode("utf-8"), headers=headers)
    op = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.monotonic()
    try:
        with op.open(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as exc:
        return "", {"ok": False, "model": model, "error": f"bridge_http_{exc.code}",
                    "latency_ms": int((time.monotonic() - t0) * 1000)}
    except Exception as exc:  # noqa: BLE001
        return "", {"ok": False, "model": model, "error": f"bridge_{type(exc).__name__}",
                    "latency_ms": int((time.monotonic() - t0) * 1000)}
    latency_ms = int((time.monotonic() - t0) * 1000)
    try:
        text = str(payload["choices"][0]["message"]["content"] or "")
    except Exception:
        return "", {"ok": False, "model": model, "error": "bridge_malformed",
                    "latency_ms": latency_ms}
    text = _CONTEXT_FOOTER_RE.sub("", text).strip()
    if not text:
        return "", {"ok": False, "model": model, "error": "bridge_empty",
                    "latency_ms": latency_ms}
    return text, {"ok": True, "model": str(payload.get("model") or model),
                  "latency_ms": latency_ms}


# Round 15 (2026-12-20): OpenAI-compatible API escalation for synthesis/challenger.
# Base URL + key + model come ONLY from environment variables; the key is used
# as an Authorization header in-process and never logged, returned, or committed.
DEFAULT_SYNTH_API_BASE = "https://api.bariska.cloud/v1"
_SYNTH_SECTIONS = ("ROOT CAUSE", "EVIDENCE", "DECISION", "RISKS", "VERIFY")


def synth_api_base() -> str:
    return str(os.environ.get("FROSTBYTE_SYNTH_API_BASE") or DEFAULT_SYNTH_API_BASE).rstrip("/")


def synth_api_model() -> str:
    return str(os.environ.get("FROSTBYTE_SYNTH_API_MODEL") or "").strip()


def validate_synth_contract(text: str, kind: str = "synthesis") -> bool:
    t = str(text or "").strip()
    if not t or t.startswith("{"):
        return False
    if kind == "challenge":
        return len(t) >= 40
    upper = t.upper()
    return all(section in upper for section in _SYNTH_SECTIONS)


def api_chat(prompt: str, *, model: str | None = None, timeout_sec: float | None = None,
             opener: Any = None, kind: str = "synthesis") -> tuple[str, dict[str, Any]]:
    """One OpenAI-compatible API completion with contract validation + one retry.

    Returns (text, meta); meta carries latency/model/error/usage/attempts only,
    never the API key.
    """
    model = model or synth_api_model()
    if not model:
        return "", {"ok": False, "model": "", "error": "api_model_unset", "attempts": 0}
    key = str(os.environ.get("FROSTBYTE_SYNTH_API_KEY") or "").strip()
    if not key:
        return "", {"ok": False, "model": model, "error": "api_key_unset", "attempts": 0}
    timeout = timeout_sec if timeout_sec is not None else bridge_timeout_sec()
    base = synth_api_base()
    op = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    current = prompt
    t0 = time.monotonic()
    last_error = "api_unknown"
    for attempt in (1, 2):
        body = {"model": model, "messages": [{"role": "user", "content": current}],
                "stream": False, "temperature": 0.2}
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
        req = urllib.request.Request(f"{base}/chat/completions",
                                     data=json.dumps(body).encode("utf-8"), headers=headers)
        try:
            with op.open(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        except urllib.error.HTTPError as exc:
            return "", {"ok": False, "model": model, "error": f"api_http_{exc.code}",
                        "attempts": attempt,
                        "latency_ms": int((time.monotonic() - t0) * 1000)}
        except Exception as exc:  # noqa: BLE001
            return "", {"ok": False, "model": model, "error": f"api_{type(exc).__name__}",
                        "attempts": attempt,
                        "latency_ms": int((time.monotonic() - t0) * 1000)}
        try:
            text = str(payload["choices"][0]["message"]["content"] or "").strip()
        except Exception:
            return "", {"ok": False, "model": model, "error": "api_malformed",
                        "attempts": attempt,
                        "latency_ms": int((time.monotonic() - t0) * 1000)}
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        usage = {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                 if isinstance(usage.get(k), (int, float))}
        if validate_synth_contract(text, kind):
            return text, {"ok": True, "model": str(payload.get("model") or model),
                          "attempts": attempt, "usage": usage,
                          "latency_ms": int((time.monotonic() - t0) * 1000)}
        last_error = "api_contract_violation"
        current = (prompt + "\n\nREMINDER: reply with exactly the required sections "
                   "ROOT CAUSE / EVIDENCE / DECISION / RISKS / VERIFY, plain text, no JSON.")
    return "", {"ok": False, "model": model, "error": last_error, "attempts": 2,
                "latency_ms": int((time.monotonic() - t0) * 1000)}


class ApiDebateProvider(DebateProvider):
    """Challenger/synthesis escalation via an OpenAI-compatible API (opt-in)."""

    name = "api"

    def __init__(self, *, mitm_dir: Path | str | None = None, model: str | None = None,
                 timeout_sec: float | None = None, opener: Any = None):
        self.mitm_dir = mitm_dir
        self.model = model
        self.timeout_sec = timeout_sec
        self.opener = opener

    def run_turn(self, prompt: str, *, actor: str = "web_relay",
                 packet: dict[str, Any] | None = None) -> DebateTurnResult:
        kind = "challenge" if "challenge" in str(actor).lower() else "synthesis"
        text, meta = api_chat(prompt, model=self.model, timeout_sec=self.timeout_sec,
                              opener=self.opener, kind=kind)
        if meta.get("ok"):
            res = _parse_turn_result(self.name, text, actor=actor,
                                     latency_ms=int(meta.get("latency_ms") or 0))
            res.session_meta = {"transport": "api", "model": meta.get("model"),
                                "fallback": False, "usage": meta.get("usage") or {}}
            return res
        fallback = NativeFlashDebateProvider(mitm_dir=self.mitm_dir).run_turn(
            prompt, actor=actor, packet=packet)
        fallback.session_meta = {"transport": "native_flash", "fallback": True,
                                 "api_error": meta.get("error"),
                                 "api_latency_ms": meta.get("latency_ms")}
        return fallback



def bridge_session_per_task() -> bool:
    """Production session-per-task opt-in (round 14 addendum, Bokir request).

    Default OFF: every bridge call opens a fresh web chat, exactly as the
    benchmark does. When FROSTBYTE_BRIDGE_SESSION_PER_TASK=1, steps of one
    task that may share context (plan continuation/challenger/synthesis)
    reuse one Gemini web session, while blind always stays fresh/separate
    for independence and different tasks never share a session.
    """
    raw = str(os.environ.get("FROSTBYTE_BRIDGE_SESSION_PER_TASK") or "").strip().lower()
    return raw in ("1", "true", "on", "yes")


class BridgeTaskSession:
    """One Gemini web session per task for shareable production steps.

    The bridge adapter has no true server-side session handle: continuity is
    the single persistent web chat in the dedicated browser tab. So the
    first shareable step opens a fresh chat (x_new_chat=True) and later
    shareable steps continue that same chat (x_new_chat=False), letting the
    web model keep context without resending history. Blind steps always
    open a fresh chat and never join the shared session; because blind runs
    first, the first shareable step re-opens its own fresh chat afterwards.

    Limits, honestly: one browser tab means sessions are sequential, not
    concurrent -- a lock serializes calls, and interleaving two tasks would
    still cross-contaminate, so callers must finish one task's shareable
    steps before starting another's. Benchmarks never use this class.
    """

    _lock = threading.Lock()

    def __init__(self, task_id: str, *, model: str | None = None,
                 timeout_sec: float | None = None, opener: Any = None):
        self.task_id = str(task_id or "")
        self.model = model
        self.timeout_sec = timeout_sec
        self.opener = opener
        self._shared_started = False

    def chat(self, prompt: str, *, step: str = "") -> tuple[str, dict[str, Any]]:
        is_blind = "blind" in str(step or "").lower()
        with self._lock:
            if is_blind:
                text, meta = bridge_chat(prompt, model=self.model,
                                         timeout_sec=self.timeout_sec,
                                         new_chat=True, opener=self.opener)
                meta = {**meta, "session": "blind_fresh", "task_id": self.task_id}
                return text, meta
            new_chat = not self._shared_started
            text, meta = bridge_chat(prompt, model=self.model,
                                     timeout_sec=self.timeout_sec,
                                     new_chat=new_chat, opener=self.opener)
            if meta.get("ok"):
                self._shared_started = True
            meta = {**meta, "session": "task_shared_new" if new_chat else "task_shared_continue",
                    "task_id": self.task_id}
            return text, meta


class BridgeDebateProvider(DebateProvider):
    """Challenger/synthesis escalation via the local Gemini web bridge.

    Falls back to native flash on any bridge failure; the fallback and its
    reason are recorded in session_meta so audits can see which transport
    actually produced the turn.
    """

    name = "bridge"

    def __init__(self, *, mitm_dir: Path | str | None = None, model: str | None = None,
                 timeout_sec: float | None = None, opener: Any = None,
                 session: BridgeTaskSession | None = None):
        self.mitm_dir = mitm_dir
        self.model = model
        self.timeout_sec = timeout_sec
        self.opener = opener
        # Session-per-task is production opt-in only; without an explicit
        # session object every call stays fresh (benchmark behaviour).
        self.session = session if bridge_session_per_task() else None

    def run_turn(self, prompt: str, *, actor: str = "web_relay",
                 packet: dict[str, Any] | None = None) -> DebateTurnResult:
        if self.session is not None:
            text, meta = self.session.chat(prompt, step=actor)
        else:
            text, meta = bridge_chat(prompt, model=self.model,
                                     timeout_sec=self.timeout_sec, opener=self.opener)
        if meta.get("ok"):
            res = _parse_turn_result(self.name, text, actor=actor,
                                     latency_ms=int(meta.get("latency_ms") or 0))
            res.session_meta = {"transport": "bridge", "model": meta.get("model"),
                                "fallback": False}
            return res
        fallback = NativeFlashDebateProvider(mitm_dir=self.mitm_dir).run_turn(
            prompt, actor=actor, packet=packet)
        fallback.session_meta = {"transport": "native_flash", "fallback": True,
                                 "bridge_error": meta.get("error"),
                                 "bridge_latency_ms": meta.get("latency_ms")}
        return fallback


def build_default_providers(
    *,
    mitm_dir: Path | str | None = None,
    relay_dir: Path | str | None = None,
    relay_id: str = "",
    web_model: str = "fast",
    web_effort: str = "low",
    helper_timeout_sec: float | None = None,
) -> dict[str, DebateProvider]:
    # The pre-execution debate is the quality-critical path, so honor the operator's
    # configured MAX model/effort (set in the web UI) instead of the hardcoded floor.
    # clamp_web_model_and_effort normalizes aliases (e.g. hydrogen-thinking -> fast/high)
    # and maps to a real sidecar model, so this cannot produce an unknown model name.
    try:
        from . import web_relay_store

        st = web_relay_store.load_state()
        max_m = str(st.get("max_web_model") or "").strip()
        max_e = str(st.get("max_web_effort") or "").strip()
        # The quality-critical debate aims at the operator's configured MAX model/effort
        # when set; otherwise it starts from the floor default. clamp_web_model_and_effort
        # ALWAYS runs (not only when a MAX exists) so a min-only config (min_web_model /
        # min_web_effort, e.g. "medium") is actually honored instead of the turn silently
        # staying at "low".
        target_model = max_m or web_model
        target_effort = max_e or web_effort
        web_model, web_effort = web_relay_store.clamp_web_model_and_effort(
            target_model, target_effort, st
        )
    except Exception:
        pass
    helper = HelperDebateProvider(mitm_dir=mitm_dir, timeout_sec=helper_timeout_sec)
    if debate_backend() == "web_relay":
        # Explicit opt-in rollback only; never the default critical path.
        return {
            "web_relay": WebRelayDebateProvider(
                relay_dir=relay_dir, relay_id=relay_id, model=web_model, effort=web_effort
            ),
            "helper": helper,
        }
    if synth_backend() == "api":
        return {"web_relay": ApiDebateProvider(mitm_dir=mitm_dir), "helper": helper}
    if synth_backend() == "bridge":
        # Explicit escalation opt-in; native fallback inside the provider.
        return {"web_relay": BridgeDebateProvider(mitm_dir=mitm_dir), "helper": helper}
    return {
        "web_relay": NativeFlashDebateProvider(mitm_dir=mitm_dir),
        "helper": helper,
    }
