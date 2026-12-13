"""Lightweight local web dashboard for monitoring AntigravityFrostByte & MITM proxy."""

from __future__ import annotations

import json
import socket
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .codex_chain_compactor import CHAIN_STATE_FILENAME as CODEX_CHAIN_STATE_FILENAME
from .config import Config
from .context_store import ContextStore
from .ledger import SavingsLedger, estimate_cached_cost_usd
from .mitm_telemetry import is_ide_helper_turn, load_quota_state, load_shaping_config, save_shaping_config
from .plugin_installer import default_plugin_target_dir, validate_plugin_dir
from .prompt_inspector import load_codex_prompt_catalog, load_prompt_catalog
from .quota_tracker import (
    CODEX_QUOTA_HISTORY_FILENAME,
    is_quota_stale,
    load_codex_quota_auth,
    load_codex_quota_history,
    load_codex_quota_state,
    load_quota_auth,
    load_quota_history,
    record_codex_quota_history,
    refresh_antigravity_quota,
    refresh_codex_quota,
    summarize_quota_history,
)

_DASHBOARD_HTML_PATH = Path(__file__).resolve().parent / "static" / "dashboard.html"
CACHE_TTL_IDLE_SECONDS = 240.0


def _parse_iso_ts(raw_ts: Any) -> float | None:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _is_port_open(host: str, port: int, timeout: float = 0.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


from .state_store import read_json_dict as _read_json_dict, read_jsonl as _read_jsonl, read_tail_lines as _read_tail_lines


def _detect_provider(host: str = "", path: str = "", model: str = "") -> str:
    """Classify an MITM/usage event into 'codex' or 'gemini'."""
    h = (host or "").lower()
    p = (path or "").lower()
    m = (model or "").lower().removeprefix("models/")
    if (
        "chatgpt.com" in h
        or "openai.com" in h
        or "/codex/" in p
        or m.startswith(("gpt-", "o1", "o3", "o4", "codex"))
    ):
        return "codex"
    return "gemini"


def _empty_provider_bucket() -> dict[str, Any]:
    return {
        "requests": 0,
        "rewrites": 0,
        "tail_rewrites": 0,
        "compactions": 0,
        "frozen_hits": 0,
        "raw_chars": 0,
        "out_chars": 0,
        "tail_raw_chars": 0,
        "tail_out_chars": 0,
        "chars_saved": 0,
        "frozen_chars_saved": 0,
        "est_tokens_saved": 0,
        "turns": 0,
        "main_turns": 0,
        "helper_turns": 0,
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "uncached_tokens": 0,
        "candidates_tokens": 0,
        "thoughts_tokens": 0,
        "output_tokens": 0,
        "cache_hit_pct": 0.0,
        "main_prompt_tokens": 0,
        "main_cached_tokens": 0,
        "main_uncached_tokens": 0,
        "main_cache_hit_pct": 0.0,
        "models": [],
    }


def collect_metrics(
    config: Config,
    *,
    mitm_dir: Path | None = None,
    mitm_port: int = 8082,
) -> dict[str, Any]:
    """Collect CLI ledger, MITM proxy ledger/debug, and runtime health metrics."""
    ledger = SavingsLedger(config.ledger_path)
    cli_summary = ledger.summarize(top_n=10)
    cli_events = ledger.read_events()
    recent_cli = list(reversed(cli_events[-25:]))

    m_dir = mitm_dir or (config.data_dir / "mitm")
    mitm_events = _read_jsonl(m_dir / "ledger.jsonl")
    by_provider: dict[str, dict[str, Any]] = {
        "gemini": _empty_provider_bucket(),
        "codex": _empty_provider_bucket(),
    }
    provider_models: dict[str, set[str]] = {"gemini": set(), "codex": set()}
    annotated_mitm: list[dict[str, Any]] = []
    for ev in mitm_events:
        prov = _detect_provider(str(ev.get("host", "")), str(ev.get("path", "")))
        b = by_provider[prov]
        b["requests"] += 1
        b["raw_chars"] += int(ev.get("raw_chars", 0))
        b["out_chars"] += int(ev.get("out_chars", 0))
        b["tail_raw_chars"] += int(ev.get("tail_raw_chars", 0))
        b["tail_out_chars"] += int(ev.get("tail_out_chars", 0))
        if ev.get("boundary", 0) > 0 and not ev.get("fresh") and not ev.get("extended"):
            b["frozen_hits"] += 1
        if not ev.get("fresh") and not ev.get("extended"):
            b["frozen_chars_saved"] += int(ev.get("prefix_saved_chars", 0))
        if ev.get("fresh") or ev.get("extended"):
            b["rewrites"] += 1
        if ev.get("tail_rewritten"):
            b["tail_rewrites"] += 1
        if ev.get("compact_fresh") or ev.get("compact_extended"):
            b["compactions"] += 1
        annotated_mitm.append({**ev, "provider": prov})

    mitm_raw_chars = sum(int(ev.get("raw_chars", 0)) for ev in mitm_events)
    mitm_out_chars = sum(int(ev.get("out_chars", 0)) for ev in mitm_events)
    mitm_tail_raw_chars = sum(int(ev.get("tail_raw_chars", 0)) for ev in mitm_events)
    mitm_tail_out_chars = sum(int(ev.get("tail_out_chars", 0)) for ev in mitm_events)
    mitm_chars_saved = max(0, mitm_raw_chars - mitm_out_chars + mitm_tail_raw_chars - mitm_tail_out_chars)
    mitm_tokens_saved = mitm_chars_saved // 4
    mitm_frozen_hits = sum(
        1 for ev in mitm_events if ev.get("boundary", 0) > 0 and not ev.get("fresh") and not ev.get("extended")
    )
    mitm_frozen_chars_saved = sum(
        int(ev.get("prefix_saved_chars", 0))
        for ev in mitm_events
        if not ev.get("fresh") and not ev.get("extended")
    )
    mitm_rewrites = sum(
        1 for ev in mitm_events if ev.get("fresh") or ev.get("extended")
    )
    mitm_tail_rewrites = sum(1 for ev in mitm_events if ev.get("tail_rewritten"))
    mitm_compactions = sum(
        1 for ev in mitm_events if ev.get("compact_fresh") or ev.get("compact_extended")
    )
    mitm_codex_chain_resets = sum(1 for ev in mitm_events if ev.get("codex_chain_reset"))
    codex_chain_raw = _read_json_dict(m_dir / CODEX_CHAIN_STATE_FILENAME)
    codex_chains_summary = {
        "active_chains": len(codex_chain_raw) if isinstance(codex_chain_raw, dict) else 0,
        "total_resets": (
            sum(int(v.get("reset_count", 0)) for v in codex_chain_raw.values() if isinstance(v, dict))
            if isinstance(codex_chain_raw, dict)
            else 0
        ),
        "max_epoch": (
            max((int(v.get("active_epoch", 0)) for v in codex_chain_raw.values() if isinstance(v, dict)), default=0)
            if isinstance(codex_chain_raw, dict)
            else 0
        ),
        "prewarmed_summaries": (
            sum(1 for v in codex_chain_raw.values() if isinstance(v, dict) and isinstance(v.get("pending_summary"), dict))
            if isinstance(codex_chain_raw, dict)
            else 0
        ),
    }
    sig_values = [
        int(ev.get("thought_signature_chars", 0))
        for ev in mitm_events
        if int(ev.get("thought_signature_chars", 0)) > 0
    ]
    mitm_thought_sig_chars_latest = sig_values[-1] if sig_values else 0
    mitm_thought_sig_chars_max = max(sig_values) if sig_values else 0

    usage_events = _read_jsonl(m_dir / "usage.jsonl")
    u_turns = len(usage_events)
    u_prompt = 0
    u_cached = 0
    u_uncached = 0
    u_candidates = 0
    u_thoughts = 0
    u_output = 0
    u_total = 0
    u_shaped = 0
    compacted_turns = 0
    m_turns = 0
    m_prompt = 0
    m_cached = 0
    m_uncached = 0
    m_candidates = 0
    m_thoughts = 0
    m_output = 0
    helper_turns = 0
    cache_drops = 0
    ttl_expired_turns = 0
    high_thought_turns = 0
    prev_main_cached_by_sess: dict[str, int] = {}
    prev_main_cb_by_sess: dict[str, int] = {}
    prev_main_ts_by_sess: dict[str, float] = {}

    annotated_usage: list[dict[str, Any]] = []
    for ev in usage_events:
        pt = int(ev.get("prompt_tokens", 0))
        ct = int(ev.get("cached_tokens", 0))
        uncached = max(0, pt - ct)
        cand = int(ev.get("candidates_tokens", 0))
        th = int(ev.get("thoughts_tokens", 0))
        out_tok = int(ev.get("output_tokens", cand + th))
        tot_tok = int(ev.get("total_tokens", 0))
        shaped = bool(ev.get("budget_shaped"))
        is_checkpoint = bool(ev.get("is_checkpoint"))
        helper = bool(
            ev.get("is_helper")
            if "is_helper" in ev
            else is_ide_helper_turn(
                int(ev.get("messages", 0)),
                str(ev.get("model", "")),
                ev.get("thinking_level_req"),
            )
        )
        non_main = helper or is_checkpoint
        sk_raw = ev.get("session_key")
        if sk_raw:
            sess_id = "|".join(str(x) for x in sk_raw) if isinstance(sk_raw, (list, tuple)) else str(sk_raw)
        elif ev.get("context_config_hash"):
            sess_id = f"cfg:{ev.get('context_config_hash')}"
        else:
            sess_id = "_default"
        prev_main_cached = prev_main_cached_by_sess.get(sess_id, 0)
        prev_main_compact_boundary = prev_main_cb_by_sess.get(sess_id, 0)
        cb = int(ev.get("compact_boundary") or 0)
        is_epoch_reset = bool(ev.get("compact_new_epoch")) or (
            cb > 0 and cb != prev_main_compact_boundary
        )
        prompt_shrank = prev_main_cached >= 10_000 and pt > 0 and pt < int(prev_main_cached * 0.7)
        baseline_reset = is_epoch_reset or prompt_shrank
        ev_ts = _parse_iso_ts(ev.get("ts"))
        raw_idle = ev.get("idle_sec")
        if raw_idle is not None:
            try:
                idle_sec: float | None = max(0.0, float(raw_idle))
            except (TypeError, ValueError):
                idle_sec = None
        else:
            prev_ts = prev_main_ts_by_sess.get(sess_id)
            idle_sec = (
                (ev_ts - prev_ts)
                if (ev_ts is not None and prev_ts is not None and ev_ts >= prev_ts)
                else None
            )
        raw_cache_drop = (
            (not non_main)
            and (not baseline_reset)
            and prev_main_cached >= 10_000
            and ct < int(prev_main_cached * 0.7)
        )
        ttl_expired = (
            raw_cache_drop
            and ct == 0
            and idle_sec is not None
            and idle_sec >= CACHE_TTL_IDLE_SECONDS
        )
        cache_drop = raw_cache_drop and (not ttl_expired)
        high_thoughts = th > max(300, cand * 2)

        u_prompt += pt
        u_cached += ct
        u_uncached += uncached
        u_candidates += cand
        u_thoughts += th
        u_output += out_tok
        u_total += tot_tok
        if shaped:
            u_shaped += 1
        if ev.get("compacted"):
            compacted_turns += 1
        if ttl_expired:
            ttl_expired_turns += 1
        if cache_drop:
            cache_drops += 1
        if high_thoughts:
            high_thought_turns += 1

        prov = _detect_provider(
            str(ev.get("host", "")),
            str(ev.get("path", "")),
            str(ev.get("model", "")),
        )
        pb = by_provider[prov]
        pb["turns"] += 1
        pb["prompt_tokens"] += pt
        pb["cached_tokens"] += ct
        pb["uncached_tokens"] += uncached
        pb["candidates_tokens"] += cand
        pb["thoughts_tokens"] += th
        pb["output_tokens"] += out_tok
        mdl_name = str(ev.get("model", "")).removeprefix("models/").strip()
        if mdl_name:
            provider_models[prov].add(mdl_name)

        if non_main:
            helper_turns += 1
            pb["helper_turns"] += 1
        else:
            m_turns += 1
            pb["main_turns"] += 1
            pb["main_prompt_tokens"] += pt
            pb["main_cached_tokens"] += ct
            pb["main_uncached_tokens"] += uncached
            m_prompt += pt
            m_cached += ct
            m_uncached += uncached
            m_candidates += cand
            m_thoughts += th
            m_output += out_tok
            if cb > 0:
                prev_main_cb_by_sess[sess_id] = cb
            if baseline_reset or ct > 0:
                prev_main_cached_by_sess[sess_id] = ct
            if ev_ts is not None:
                prev_main_ts_by_sess[sess_id] = ev_ts

        annotated_usage.append({
            **ev,
            "provider": prov,
            "uncached_tokens": uncached,
            "is_helper": helper,
            "is_checkpoint": is_checkpoint,
            "cache_drop": cache_drop,
            "ttl_expired": ttl_expired,
            "idle_sec": round(idle_sec, 1) if idle_sec is not None else None,
            "high_thoughts": high_thoughts,
            "compacted": bool(ev.get("compacted")),
            "thought_signature_chars": int(ev.get("thought_signature_chars", 0)),
        })

    shaping_cfg = load_shaping_config(m_dir)
    quota_state = load_quota_state(m_dir)
    if not (m_dir / "quota_history.jsonl").is_file():
        from .quota_tracker import record_quota_history
        record_quota_history(m_dir, quota_state)
    quota_history = summarize_quota_history(load_quota_history(m_dir), quota_state)
    quota_auth = load_quota_auth(m_dir)
    quota_refresh_available = bool(quota_auth.get("host") and quota_auth.get("authorization"))

    codex_quota_state = load_codex_quota_state(m_dir)
    if not (m_dir / CODEX_QUOTA_HISTORY_FILENAME).is_file():
        record_codex_quota_history(m_dir, codex_quota_state)
    codex_quota_history = summarize_quota_history(load_codex_quota_history(m_dir), codex_quota_state)
    codex_quota_auth = load_codex_quota_auth(m_dir)
    codex_quota_refresh_available = bool(codex_quota_auth.get("authorization") or codex_quota_auth.get("cookie"))

    prompt_catalog = load_prompt_catalog(m_dir)
    codex_prompt_catalog = load_codex_prompt_catalog(m_dir)
    prompt_strip_turns = sum(1 for ev in usage_events if int(ev.get("stripped_count", 0)) > 0)
    prompt_strip_chars = sum(int(ev.get("stripped_chars", 0)) for ev in usage_events)

    frozen_count = 0
    for store_name in ("frozen_prefixes.json", "compact_epochs.json"):
        store_path = m_dir / store_name
        if store_path.is_file():
            try:
                fdata = json.loads(store_path.read_text(encoding="utf-8"))
                if isinstance(fdata, dict):
                    frozen_count += len(fdata)
            except (OSError, json.JSONDecodeError):
                pass

    plugin_dir = default_plugin_target_dir()
    plugin_installed = plugin_dir.is_dir()
    plugin_issues = validate_plugin_dir(plugin_dir, check_sync=True) if plugin_installed else ["Not installed"]

    for prov, pb in by_provider.items():
        csaved = max(
            0,
            pb["raw_chars"] - pb["out_chars"] + pb["tail_raw_chars"] - pb["tail_out_chars"],
        )
        pb["chars_saved"] = csaved
        pb["est_tokens_saved"] = csaved // 4
        pb["cache_hit_pct"] = (
            round((pb["cached_tokens"] / pb["prompt_tokens"]) * 100.0, 1)
            if pb["prompt_tokens"] > 0
            else 0.0
        )
        pb["main_cache_hit_pct"] = (
            round((pb["main_cached_tokens"] / pb["main_prompt_tokens"]) * 100.0, 1)
            if pb["main_prompt_tokens"] > 0
            else 0.0
        )
        pb["models"] = sorted(provider_models[prov])

    total_tokens_saved = int(cli_summary.get("total_est_tokens_saved", 0)) + mitm_tokens_saved

    return {
        "version": __version__,
        "runtime": {
            "mitm_active": _is_port_open("127.0.0.1", mitm_port),
            "mitm_port": mitm_port,
            "plugin_installed": plugin_installed,
            "plugin_healthy": plugin_installed and len(plugin_issues) == 0,
            "plugin_issues": plugin_issues,
        },
        "totals": {
            "est_tokens_saved": total_tokens_saved,
            "cli_tokens_saved": int(cli_summary.get("total_est_tokens_saved", 0)),
            "mitm_tokens_saved": mitm_tokens_saved,
            "cost_estimate": estimate_cached_cost_usd(total_tokens_saved),
        },
        "cli": {
            "summary": cli_summary,
            "recent": recent_cli,
        },
        "mitm": {
            "requests": len(mitm_events),
            "rewrites": mitm_rewrites,
            "tail_rewrites": mitm_tail_rewrites,
            "compactions": mitm_compactions,
            "codex_chain_resets": mitm_codex_chain_resets,
            "codex_chains": codex_chains_summary,
            "thought_sig_chars_latest": mitm_thought_sig_chars_latest,
            "thought_sig_chars_max": mitm_thought_sig_chars_max,
            "frozen_hits": mitm_frozen_hits,
            "frozen_prefixes": frozen_count,
            "raw_chars": mitm_raw_chars,
            "out_chars": mitm_out_chars,
            "tail_raw_chars": mitm_tail_raw_chars,
            "tail_out_chars": mitm_tail_out_chars,
            "chars_saved": mitm_chars_saved,
            "frozen_chars_saved": mitm_frozen_chars_saved,
            "est_tokens_saved": mitm_tokens_saved,
            "by_provider": by_provider,
            "recent": list(reversed(annotated_mitm[-25:])),
            "debug_tail": list(reversed(_read_tail_lines(m_dir / "debug.jsonl", limit=30))),
            "quota": quota_state,
            "quota_history": quota_history,
            "quota_refresh_available": quota_refresh_available,
            "codex_quota": codex_quota_state,
            "codex_quota_history": codex_quota_history,
            "codex_quota_refresh_available": codex_quota_refresh_available,
            "prompt_catalog": {
                **prompt_catalog,
                "strip_turns": prompt_strip_turns,
                "strip_chars_total": prompt_strip_chars,
            },
            "codex_prompt_catalog": {
                **codex_prompt_catalog,
                "strip_turns": prompt_strip_turns,
                "strip_chars_total": prompt_strip_chars,
            },
            "output_usage": {
                "turns": u_turns,
                "prompt_tokens": u_prompt,
                "cached_tokens": u_cached,
                "uncached_tokens": u_uncached,
                "candidates_tokens": u_candidates,
                "thoughts_tokens": u_thoughts,
                "output_tokens": u_output,
                "total_tokens": u_total,
                "avg_output_per_turn": (u_output // u_turns) if u_turns else 0,
                "avg_thoughts_per_turn": (u_thoughts // u_turns) if u_turns else 0,
                "thoughts_share_pct": round((u_thoughts / u_output) * 100.0, 1) if u_output > 0 else 0.0,
                "cache_hit_pct": round((u_cached / u_prompt) * 100.0, 1) if u_prompt > 0 else 0.0,
                "budget_shaped_turns": u_shaped,
                "compacted_turns": compacted_turns,
                "helper_turns": helper_turns,
                "cache_drops": cache_drops,
                "ttl_expired_turns": ttl_expired_turns,
                "high_thought_turns": high_thought_turns,
                "main": {
                    "turns": m_turns,
                    "prompt_tokens": m_prompt,
                    "cached_tokens": m_cached,
                    "uncached_tokens": m_uncached,
                    "candidates_tokens": m_candidates,
                    "thoughts_tokens": m_thoughts,
                    "output_tokens": m_output,
                    "avg_output_per_turn": (m_output // m_turns) if m_turns else 0,
                    "thoughts_share_pct": round((m_thoughts / m_output) * 100.0, 1) if m_output > 0 else 0.0,
                    "cache_hit_pct": round((m_cached / m_prompt) * 100.0, 1) if m_prompt > 0 else 0.0,
                },
                "shaping_config": shaping_cfg,
                "recent": list(reversed(annotated_usage[-40:])),
            },
        },
        "context_store": ContextStore(config.context_db_path).stats(),
    }


def render_dashboard_html() -> str:
    """Return the dashboard HTML page from ``static/dashboard.html``."""
    return _DASHBOARD_HTML_PATH.read_text(encoding="utf-8")


def make_handler(config: Config, *, mitm_dir: Path | None = None, mitm_port: int = 8082):
    """Create a request handler bound to the given Config."""
    m_dir = mitm_dir or (config.data_dir / "mitm")
    quota_refresh_lock = threading.Lock()
    last_auto_refresh_ts = [0.0]
    last_codex_auto_refresh_ts = [0.0]

    def _maybe_schedule_quota_refresh(payload: dict[str, Any]) -> None:
        mitm = payload.get("mitm") or {}
        now = time.monotonic()

        if mitm.get("quota_refresh_available") and is_quota_stale(mitm.get("quota"), max_age_seconds=60.0):
            with quota_refresh_lock:
                do_ag = (now - last_auto_refresh_ts[0]) >= 30.0
                if do_ag:
                    last_auto_refresh_ts[0] = now
            if do_ag:
                def _bg_ag() -> None:
                    try:
                        refresh_antigravity_quota(m_dir)
                    except Exception:
                        pass
                threading.Thread(target=_bg_ag, daemon=True).start()

        if mitm.get("codex_quota_refresh_available") and is_quota_stale(mitm.get("codex_quota"), max_age_seconds=60.0):
            with quota_refresh_lock:
                do_cx = (now - last_codex_auto_refresh_ts[0]) >= 30.0
                if do_cx:
                    last_codex_auto_refresh_ts[0] = now
            if do_cx:
                def _bg_cx() -> None:
                    try:
                        refresh_codex_quota(m_dir)
                    except Exception:
                        pass
                threading.Thread(target=_bg_cx, daemon=True).start()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            self._send(
                status,
                "application/json; charset=utf-8",
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in {"/", "/index.html"}:
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", render_dashboard_html().encode("utf-8"))
                return
            if path == "/api/metrics":
                payload = collect_metrics(config, mitm_dir=m_dir, mitm_port=mitm_port)
                _maybe_schedule_quota_refresh(payload)
                self._send_json(HTTPStatus.OK, payload)
                return
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/api/quota/refresh":
                provider = ""
                if "?" in self.path:
                    qs = self.path.split("?", 1)[1]
                    for part in qs.split("&"):
                        if part.startswith("provider="):
                            provider = part.split("=", 1)[1].strip().lower()
                if not provider:
                    try:
                        clen = int(self.headers.get("Content-Length", "0"))
                    except ValueError:
                        clen = 0
                    if 0 < clen <= 4096:
                        try:
                            body_obj = json.loads(self.rfile.read(clen).decode("utf-8"))
                            if isinstance(body_obj, dict):
                                provider = str(body_obj.get("provider") or "").strip().lower()
                        except Exception:
                            pass

                if provider == "codex":
                    res = refresh_codex_quota(m_dir)
                elif provider == "all":
                    ag_res = refresh_antigravity_quota(m_dir)
                    cx_res = refresh_codex_quota(m_dir)
                    if ag_res.get("ok") or cx_res.get("ok"):
                        res = {"ok": True, "antigravity": ag_res, "codex": cx_res}
                    elif ag_res.get("reason") == "no_auth" and cx_res.get("reason") == "no_auth":
                        res = {"ok": False, "reason": "no_auth", "error": "No captured auth context yet."}
                    else:
                        res = {"ok": False, "reason": "upstream_failed", "antigravity": ag_res, "codex": cx_res}
                else:
                    res = refresh_antigravity_quota(m_dir)
                if res.get("ok"):
                    self._send_json(HTTPStatus.OK, res)
                elif res.get("reason") == "no_auth":
                    self._send_json(HTTPStatus.CONFLICT, res)
                else:
                    self._send_json(HTTPStatus.BAD_GATEWAY, res)
                return
            if path != "/api/shaping":
                self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")
                return
            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length"})
                return
            if content_length < 0 or content_length > 65536:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Payload out of bounds"})
                return
            raw = self.rfile.read(content_length) if content_length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON"})
                return
            if not isinstance(body, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Expected JSON object"})
                return
            for bool_key in (
                "adaptive_thinking",
                "auto_compact",
                "drop_old_thoughts",
                "minify_tool_schemas",
                "compact_manifests",
                "model_condense_enabled",
                "tail_read_dedup",
                "pin_system_instruction",
                "relocate_dynamic_sys_tags",
                "codex_chain_reset_enabled",
                "codex_chain_reset_llm_enabled",
                "frostshield_enabled",
                "frostshield_checkpoint_preslim",
                "frostshield_ground_truth",
                "frostshield_archive_tool_args",
                "frostshield_auto_slice_read",
                "native_checkpoint_strip_snapshots",
            ):
                if bool_key in body and not isinstance(body[bool_key], bool):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"{bool_key} must be boolean"})
                    return
            if "compactor_priority" in body:
                cp = body["compactor_priority"]
                valid_priorities = {"frostbyte_first", "native_first", "frostbyte_only", "native_only", "off"}
                if not isinstance(cp, str) or cp.strip().lower() not in valid_priorities:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "compactor_priority must be one of: " + ", ".join(sorted(valid_priorities))},
                    )
                    return
            if "compact_mode" in body:
                cm = body["compact_mode"]
                if not isinstance(cm, str) or cm.strip().lower() not in {"deterministic", "llm_fallback"}:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "compact_mode must be 'deterministic' or 'llm_fallback'"},
                    )
                    return
            if "model_condense_mode" in body:
                mcm = body["model_condense_mode"]
                if not isinstance(mcm, str) or mcm.strip().lower() not in {"deterministic", "llm_fallback"}:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "model_condense_mode must be 'deterministic' or 'llm_fallback'"},
                    )
                    return
            if "model_condense_llm_model" in body:
                mclm = body["model_condense_llm_model"]
                if not isinstance(mclm, str) or not mclm.strip():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "model_condense_llm_model must be a non-empty string"},
                    )
                    return
            if "compact_llm_model" in body:
                clm = body["compact_llm_model"]
                if not isinstance(clm, str) or not clm.strip():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "compact_llm_model must be a non-empty string"},
                    )
                    return
            if "codex_chain_reset_summary_model" in body:
                ccsm = body["codex_chain_reset_summary_model"]
                if not isinstance(ccsm, str) or not ccsm.strip():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "codex_chain_reset_summary_model must be a non-empty string"},
                    )
                    return
            if "routine_thinking_level" in body:
                rtl = body["routine_thinking_level"]
                if not isinstance(rtl, str) or not rtl.strip():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "routine_thinking_level must be a non-empty string"},
                    )
                    return
            if "native_checkpoint_model" in body and not isinstance(body["native_checkpoint_model"], str):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "native_checkpoint_model must be a string"},
                )
                return
            if "native_checkpoint_thinking" in body:
                nct = body["native_checkpoint_thinking"]
                if not isinstance(nct, str) or nct.strip().lower() not in {"auto", "off", "low"}:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "native_checkpoint_thinking must be 'auto', 'off', or 'low'"},
                    )
                    return
            for int_key in (
                "routine_thinking_budget",
                "thinking_budget_cap",
                "max_output_tokens_cap",
                "model_condense_thinking_budget",
            ):
                if int_key in body:
                    val = body[int_key]
                    if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": f"{int_key} must be integer >= 0"},
                        )
                        return
            native_bounds = {
                "native_checkpoint_max_tokens": 16_000,
                "native_checkpoint_token_threshold": 8_000,
                "ambient_skill_desc_max_chars": 40,
                "model_condense_min_chars": 500,
                "codex_chain_reset_idle_sec": 60,
                "restart_compact_min_idle_sec": 60,
            }
            for int_key, minimum in native_bounds.items():
                if int_key in body:
                    val = body[int_key]
                    if not isinstance(val, int) or isinstance(val, bool) or (val != 0 and val < minimum):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": f"{int_key} must be 0 or integer >= {minimum}"},
                        )
                        return
            compact_bounds = {
                "compact_min_messages": 10,
                "compact_min_chars": 20_000,
                "compact_summary_budget": 2_000,
                "compact_keep_recent_turns": 0,
                "tool_desc_max_chars": 40,
                "model_condense_budget": 300,
                "codex_chain_reset_token_threshold": 20_000,
                "codex_chain_reset_min_delta_turns": 4,
                "codex_chain_reset_keep_recent_turns": 1,
                "codex_chain_reset_summary_budget": 2_000,
                "frostshield_checkpoint_keep_tail_msgs": 4,
                "frostshield_checkpoint_min_chars": 20_000,
                "frostshield_archive_tool_args_min_chars": 400,
                "frostshield_archive_tool_args_keep_tail_msgs": 8,
            }
            for int_key, minimum in compact_bounds.items():
                if int_key in body:
                    val = body[int_key]
                    if not isinstance(val, int) or isinstance(val, bool) or val < minimum:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": f"{int_key} must be integer >= {minimum}"},
                        )
                        return
            if "disabled_prompt_components" in body:
                dpc = body["disabled_prompt_components"]
                if (
                    not isinstance(dpc, list)
                    or len(dpc) > 500
                    or any(not isinstance(x, str) or not x.strip() or len(x) > 256 for x in dpc)
                ):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "disabled_prompt_components must be a list of <=500 non-empty strings"},
                    )
                    return
            saved = save_shaping_config(m_dir, body)
            self._send_json(HTTPStatus.OK, {"ok": True, "shaping_config": saved})

    return _Handler


def serve_dashboard(
    config: Config,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    mitm_port: int = 8082,
    open_browser: bool = True,
) -> int:
    """Start the blocking HTTP dashboard server until interrupted."""
    server = ThreadingHTTPServer((host, port), make_handler(config, mitm_port=mitm_port))
    url = f"http://{host}:{server.server_port}/"
    print(f"AntigravityFrostByte Monitor running at {url} (Press Ctrl+C to stop)", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
