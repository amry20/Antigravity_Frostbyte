"""Lightweight local web dashboard for monitoring AntigravityFrostByte & MITM proxy."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__, collab_blackboard, relay_health, smart_router, web_relay_cdp, web_relay_client, web_relay_store
from .codex_chain_compactor import CHAIN_STATE_FILENAME as CODEX_CHAIN_STATE_FILENAME
from .config import Config
from .context_store import ContextStore
from .ledger import SavingsLedger, estimate_cached_cost_usd
from .mitm_telemetry import is_ide_helper_turn, load_quota_state, load_shaping_config, save_shaping_config
from .plugin_installer import default_plugin_target_dir, validate_plugin_dir
from .prompt_inspector import load_codex_prompt_catalog, load_prompt_catalog
from .quota_tracker import (
    CODEX_QUOTA_HISTORY_FILENAME,
    QUOTA_HISTORY_FILENAME,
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
_SERVER_STARTED_AT = time.time()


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


from .state_store import read_json_dict as _read_json_dict, read_jsonl as _raw_read_jsonl, read_tail_lines as _read_tail_lines


_JSONL_CACHE_LOCK = threading.Lock()
_JSONL_CACHE: dict[Path, tuple[int, int, int, list[dict[str, Any]]]] = {}
_METRICS_CACHE_LOCK = threading.Lock()
_JSON_KEY_COUNT_CACHE: dict[Path, tuple[int, int, int]] = {}
_CLI_METRICS_CACHE: dict[Path, tuple[int, int, dict[str, Any], list[dict[str, Any]]]] = {}
_MITM_LEDGER_AGG_CACHE: dict[Path, tuple[int, int, dict[str, Any]]] = {}
_USAGE_AGG_CACHE: dict[Path, tuple[int, int, dict[str, Any]]] = {}
_QUOTA_HIST_CACHE: dict[Path, tuple[int, int, list[dict[str, Any]]]] = {}
_PLUGIN_SYNC_CACHE: dict[Path, tuple[float, int, bool, list[str]]] = {}
_PLUGIN_SYNC_TTL_SECONDS = 10.0


def _read_jsonl_with_sig_view(path: Path) -> tuple[list[dict[str, Any]], int, int, int]:
    """Stat-cached incremental JSONL reader returning internal list view (do not mutate!)."""
    try:
        resolved = path.resolve()
        st = resolved.stat()
    except OSError:
        return [], 0, 0, 0
    size = int(st.st_size)
    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
    with _JSONL_CACHE_LOCK:
        cached = _JSONL_CACHE.get(resolved)
        if cached is not None:
            c_size, c_mtime, c_gen, c_rows = cached
            if size == c_size and mtime_ns == c_mtime:
                return c_rows, size, mtime_ns, c_gen
            if size > c_size and c_size > 0:
                try:
                    with resolved.open("rb") as fh:
                        fh.seek(c_size - 1)
                        prev_b = fh.read(1)
                        if prev_b == b"\n":
                            tail_bytes = fh.read(size - c_size)
                            if tail_bytes.endswith(b"\n"):
                                new_rows = list(c_rows)
                                for raw_ln in tail_bytes.decode("utf-8", errors="replace").splitlines():
                                    s = raw_ln.strip()
                                    if not s:
                                        continue
                                    try:
                                        obj = json.loads(s)
                                    except json.JSONDecodeError:
                                        continue
                                    if isinstance(obj, dict):
                                        new_rows.append(obj)
                                _JSONL_CACHE[resolved] = (size, mtime_ns, c_gen, new_rows)
                                return new_rows, size, mtime_ns, c_gen
                except OSError:
                    pass
            next_gen = c_gen + 1
        else:
            next_gen = 1
    rows = _raw_read_jsonl(path, limit=None)
    with _JSONL_CACHE_LOCK:
        _JSONL_CACHE[resolved] = (size, mtime_ns, next_gen, rows)
    return rows, size, mtime_ns, next_gen


def _read_jsonl_with_sig(path: Path) -> tuple[list[dict[str, Any]], int, int, int]:
    """Stat-cached incremental JSONL reader returning (rows, size, mtime_ns, generation)."""
    rows, size, mtime_ns, gen = _read_jsonl_with_sig_view(path)
    return list(rows), size, mtime_ns, gen


def _cached_load_quota_history(m_dir: Path, filename: str) -> list[dict[str, Any]]:
    qpath = m_dir / filename
    try:
        resolved = qpath.resolve()
        st = resolved.stat()
        size = int(st.st_size)
        mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
    except OSError:
        return []
    with _METRICS_CACHE_LOCK:
        cached = _QUOTA_HIST_CACHE.get(resolved)
        if cached is not None and cached[0] == size and cached[1] == mtime_ns:
            return list(cached[2])
    items = load_quota_history(m_dir, history_filename=filename)
    with _METRICS_CACHE_LOCK:
        _QUOTA_HIST_CACHE[resolved] = (size, mtime_ns, list(items))
    return items


def _cached_validate_plugin(plugin_dir: Path) -> tuple[bool, list[str]]:
    if not plugin_dir.is_dir():
        return False, ["Not installed"]
    try:
        resolved = plugin_dir.resolve()
        st = resolved.stat()
        mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
    except OSError:
        return True, validate_plugin_dir(plugin_dir, check_sync=True)
    now = time.monotonic()
    with _METRICS_CACHE_LOCK:
        cached = _PLUGIN_SYNC_CACHE.get(resolved)
        if (
            cached is not None
            and (now - cached[0]) < _PLUGIN_SYNC_TTL_SECONDS
            and cached[1] == mtime_ns
        ):
            return cached[2], list(cached[3])
    issues = validate_plugin_dir(plugin_dir, check_sync=True)
    with _METRICS_CACHE_LOCK:
        _PLUGIN_SYNC_CACHE[resolved] = (now, mtime_ns, True, list(issues))
    return True, issues


def _read_jsonl(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    """Stat-cached incremental JSONL reader for fast dashboard polling."""
    rows, _, _, _ = _read_jsonl_with_sig(path)
    return list(rows[-limit:]) if (limit is not None and len(rows) > limit) else rows


def _count_json_dict_keys(path: Path) -> int:
    """Stat-cached dict key count for large JSON state files (e.g. frozen_prefixes.json)."""
    try:
        resolved = path.resolve()
        st = resolved.stat()
    except OSError:
        return 0
    size = int(st.st_size)
    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
    with _METRICS_CACHE_LOCK:
        cached = _JSON_KEY_COUNT_CACHE.get(resolved)
        if cached is not None and cached[0] == size and cached[1] == mtime_ns:
            return cached[2]
    count = 0
    try:
        fdata = json.loads(resolved.read_text(encoding="utf-8"))
        if isinstance(fdata, dict):
            count = len(fdata)
    except (OSError, json.JSONDecodeError):
        return 0
    with _METRICS_CACHE_LOCK:
        _JSON_KEY_COUNT_CACHE[resolved] = (size, mtime_ns, count)
    return count


def _get_cli_metrics(ledger_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Stat-cached SavingsLedger summary and recent CLI events (single incremental read)."""
    try:
        resolved = ledger_path.resolve()
        st = resolved.stat()
        size = int(st.st_size)
        mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
    except OSError:
        return SavingsLedger(ledger_path).summarize(top_n=10, events=[]), []
    with _METRICS_CACHE_LOCK:
        cached = _CLI_METRICS_CACHE.get(resolved)
        if cached is not None and cached[0] == size and cached[1] == mtime_ns:
            return dict(cached[2]), list(cached[3])
    cli_events = _read_jsonl(ledger_path)
    cli_summary = SavingsLedger(ledger_path).summarize(top_n=10, events=cli_events)
    recent_cli = list(reversed(cli_events[-25:]))
    with _METRICS_CACHE_LOCK:
        _CLI_METRICS_CACHE[resolved] = (size, mtime_ns, dict(cli_summary), list(recent_cli))
    return cli_summary, recent_cli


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


_PREFIX_SENSITIVE_KEYS = (
    "disabled_prompt_components",
    "minify_tool_schemas",
    "compact_manifests",
    "tool_desc_max_chars",
    "pin_system_instruction",
    "relocate_dynamic_sys_tags",
)


def _detect_active_fat_sessions(
    m_dir: Path,
    *,
    min_tokens: int = 50_000,
    max_age_sec: float = 600.0,
) -> list[dict[str, Any]]:
    """Return recent non-helper sessions whose latest prompt_tokens >= min_tokens."""
    usage_path = m_dir / "usage.jsonl"
    if not usage_path.exists():
        return []
    now = time.time()
    latest_by_session: dict[str, dict[str, Any]] = {}
    for line in _read_tail_lines(usage_path, 120):
        try:
            row = json.loads(line)
        except Exception:
            continue
        if not isinstance(row, dict):
            continue
        ev_model = str(row.get("model", ""))
        ev_ml = ev_model.lower()
        helper = bool(
            row.get("is_helper")
            if ("is_helper" in row and "flash-lite" not in ev_ml and "sonar" not in ev_ml)
            else is_ide_helper_turn(
                int(row.get("messages", 0)),
                ev_model,
                row.get("thinking_level_req"),
            )
        )
        if helper or row.get("is_checkpoint") or row.get("turn_kind") == "checkpoint":
            continue
        ts = _parse_iso_ts(row.get("ts"))
        if ts is None or (now - ts) > max_age_sec:
            continue
        sid = str(row.get("session_id") or row.get("session_pin_key") or "").strip()
        if not sid:
            continue
        pt = int(row.get("prompt_tokens") or 0)
        prev = latest_by_session.get(sid)
        if prev is None or ts >= prev["ts"]:
            latest_by_session[sid] = {
                "session_id": sid,
                "prompt_tokens": pt,
                "cached_tokens": int(row.get("cached_tokens") or 0),
                "model": str(row.get("model") or ""),
                "ts": ts,
            }
    fat = [
        {k: v for k, v in info.items() if k != "ts"}
        for info in latest_by_session.values()
        if info["prompt_tokens"] >= min_tokens
    ]
    fat.sort(key=lambda item: -item["prompt_tokens"])
    return fat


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
        "cache_drops": 0,
        "upstream_cache_drops": 0,
        "replica_drift_drops": 0,
        "local_cache_drops": 0,
        "ttl_expired_turns": 0,
        "models": [],
    }


def _clone_mitm_agg_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        **state,
        "by_provider": {p: dict(b) for p, b in state["by_provider"].items()},
        "recent": deque(state["recent"], maxlen=25),
    }


def _collect_mitm_ledger_agg(ledger_path: Path) -> dict[str, Any]:
    """Incrementally aggregate mitm/ledger.jsonl metrics across /api/metrics calls."""
    events, _, _, gen = _read_jsonl_with_sig_view(ledger_path)
    total_len = len(events)
    try:
        resolved = ledger_path.resolve()
    except OSError:
        resolved = ledger_path

    state: dict[str, Any] | None = None
    start_idx = 0
    if gen > 0:
        with _METRICS_CACHE_LOCK:
            cached = _MITM_LEDGER_AGG_CACHE.get(resolved)
            if cached is not None and cached[0] == gen:
                c_count = cached[1]
                if total_len == c_count:
                    return _clone_mitm_agg_state(cached[2])
                if total_len > c_count:
                    state = _clone_mitm_agg_state(cached[2])
                    start_idx = c_count

    if state is None:
        state = {
            "requests": 0,
            "by_provider": {
                "gemini": _empty_provider_bucket(),
                "codex": _empty_provider_bucket(),
            },
            "raw_chars": 0,
            "out_chars": 0,
            "tail_raw_chars": 0,
            "tail_out_chars": 0,
            "frozen_hits": 0,
            "frozen_chars_saved": 0,
            "rewrites": 0,
            "tail_rewrites": 0,
            "compactions": 0,
            "codex_chain_resets": 0,
            "thought_sig_chars_latest": 0,
            "thought_sig_chars_max": 0,
            "recent": deque(maxlen=25),
        }

    recent_start = max(start_idx, total_len - 25)
    by_prov = state["by_provider"]
    recent_q: deque[dict[str, Any]] = state["recent"]

    for idx in range(start_idx, total_len):
        ev = events[idx]
        prov = _detect_provider(str(ev.get("host", "")), str(ev.get("path", "")))
        b = by_prov[prov]
        rc = int(ev.get("raw_chars", 0))
        oc = int(ev.get("out_chars", 0))
        trc = int(ev.get("tail_raw_chars", 0))
        toc = int(ev.get("tail_out_chars", 0))
        fresh = bool(ev.get("fresh"))
        extended = bool(ev.get("extended"))
        frozen_hit = ev.get("boundary", 0) > 0 and not fresh and not extended
        not_rewritten = not fresh and not extended
        psc = int(ev.get("prefix_saved_chars", 0)) if not_rewritten else 0
        tail_rew = bool(ev.get("tail_rewritten"))
        comp = bool(ev.get("compact_fresh") or ev.get("compact_extended"))
        if (ev.get("stage") == "tail_only") or (
            not fresh and not extended and not comp and tail_rew and trc > 0 and rc == trc and oc == toc
        ):
            rc = 0
            oc = 0

        b["requests"] += 1
        b["raw_chars"] += rc
        b["out_chars"] += oc
        b["tail_raw_chars"] += trc
        b["tail_out_chars"] += toc
        if frozen_hit:
            b["frozen_hits"] += 1
        if not_rewritten:
            b["frozen_chars_saved"] += psc
        if not not_rewritten:
            b["rewrites"] += 1
        if tail_rew:
            b["tail_rewrites"] += 1
        if comp:
            b["compactions"] += 1

        state["requests"] += 1
        state["raw_chars"] += rc
        state["out_chars"] += oc
        state["tail_raw_chars"] += trc
        state["tail_out_chars"] += toc
        if frozen_hit:
            state["frozen_hits"] += 1
        if not_rewritten:
            state["frozen_chars_saved"] += psc
        if not not_rewritten:
            state["rewrites"] += 1
        if tail_rew:
            state["tail_rewrites"] += 1
        if comp:
            state["compactions"] += 1
        if ev.get("codex_chain_reset"):
            state["codex_chain_resets"] += 1
        sig_val = int(ev.get("thought_signature_chars", 0))
        if sig_val > 0:
            state["thought_sig_chars_latest"] = sig_val
            if sig_val > state["thought_sig_chars_max"]:
                state["thought_sig_chars_max"] = sig_val
        if idx >= recent_start:
            recent_q.append({**ev, "provider": prov})

    if gen > 0:
        with _METRICS_CACHE_LOCK:
            _MITM_LEDGER_AGG_CACHE[resolved] = (gen, total_len, _clone_mitm_agg_state(state))
    return state


def _clone_usage_agg_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        **state,
        "by_provider": {p: dict(b) for p, b in state["by_provider"].items()},
        "provider_models": {p: set(m) for p, m in state["provider_models"].items()},
        "prev_main_cached_by_sess": dict(state["prev_main_cached_by_sess"]),
        "prev_main_peak_cached_by_sess": dict(state["prev_main_peak_cached_by_sess"]),
        "seen_main_pts_by_sess": {k: deque(v, maxlen=16) for k, v in state["seen_main_pts_by_sess"].items()},
        "prev_main_cb_by_sess": dict(state["prev_main_cb_by_sess"]),
        "prev_main_ts_by_sess": dict(state["prev_main_ts_by_sess"]),
        "recent": deque(state["recent"], maxlen=40),
    }


def _collect_usage_agg(usage_path: Path) -> dict[str, Any]:
    """Incrementally aggregate mitm/usage.jsonl metrics across /api/metrics calls."""
    usage_events, _, _, gen = _read_jsonl_with_sig_view(usage_path)
    total_len = len(usage_events)
    try:
        resolved = usage_path.resolve()
    except OSError:
        resolved = usage_path

    state: dict[str, Any] | None = None
    start_idx = 0
    if gen > 0:
        with _METRICS_CACHE_LOCK:
            cached = _USAGE_AGG_CACHE.get(resolved)
            if cached is not None and cached[0] == gen:
                c_count = cached[1]
                if total_len == c_count:
                    return _clone_usage_agg_state(cached[2])
                if total_len > c_count:
                    state = _clone_usage_agg_state(cached[2])
                    start_idx = c_count

    if state is None:
        state = {
            "u_turns": 0,
            "u_prompt": 0,
            "u_cached": 0,
            "u_uncached": 0,
            "u_candidates": 0,
            "u_thoughts": 0,
            "u_output": 0,
            "u_total": 0,
            "u_shaped": 0,
            "compacted_turns": 0,
            "m_turns": 0,
            "m_prompt": 0,
            "m_cached": 0,
            "m_uncached": 0,
            "m_candidates": 0,
            "m_thoughts": 0,
            "m_output": 0,
            "helper_turns": 0,
            "cache_drops": 0,
            "upstream_cache_drops": 0,
            "replica_drift_drops": 0,
            "ttl_expired_turns": 0,
            "high_thought_turns": 0,
            "upstream_errors": 0,
            "http_errors": 0,
            "prompt_strip_turns": 0,
            "prompt_strip_chars": 0,
            "by_provider": {
                "gemini": _empty_provider_bucket(),
                "codex": _empty_provider_bucket(),
            },
            "provider_models": {"gemini": set(), "codex": set()},
            "prev_main_cached_by_sess": {},
            "prev_main_peak_cached_by_sess": {},
            "seen_main_pts_by_sess": {},
            "prev_main_cb_by_sess": {},
            "prev_main_ts_by_sess": {},
            "recent": deque(maxlen=40),
        }

    recent_start = max(start_idx, total_len - 40)
    by_prov = state["by_provider"]
    provider_models = state["provider_models"]
    prev_main_cached_by_sess = state["prev_main_cached_by_sess"]
    prev_main_peak_cached_by_sess = state["prev_main_peak_cached_by_sess"]
    seen_main_pts_by_sess = state["seen_main_pts_by_sess"]
    prev_main_cb_by_sess = state["prev_main_cb_by_sess"]
    prev_main_ts_by_sess = state["prev_main_ts_by_sess"]
    recent_q: deque[dict[str, Any]] = state["recent"]

    for idx in range(start_idx, total_len):
        ev = usage_events[idx]
        state["u_turns"] += 1
        pt = int(ev.get("prompt_tokens") or 0)
        ct = int(ev.get("cached_tokens") or 0)
        uncached = max(0, pt - ct)
        cand = int(ev.get("candidates_tokens") or 0)
        th = int(ev.get("thoughts_tokens") or 0)
        out_tok = int(ev.get("output_tokens") if ev.get("output_tokens") is not None else (cand + th))
        tot_tok = int(ev.get("total_tokens") or 0)
        shaped = bool(ev.get("budget_shaped"))
        is_checkpoint = bool(ev.get("is_checkpoint"))
        ev_model = str(ev.get("model", ""))
        ev_ml = ev_model.lower()
        helper = bool(
            ev.get("is_helper")
            if ("is_helper" in ev and "flash-lite" not in ev_ml and "sonar" not in ev_ml)
            else is_ide_helper_turn(
                int(ev.get("messages", 0)),
                ev_model,
                ev.get("thinking_level_req"),
            )
        )
        non_main = helper or is_checkpoint
        sk_raw = ev.get("session_key") or ev.get("session_id")
        if sk_raw:
            sess_id = "|".join(str(x) for x in sk_raw) if isinstance(sk_raw, (list, tuple)) else str(sk_raw)
        elif ev.get("context_config_hash"):
            sess_id = f"cfg:{ev.get('context_config_hash')}"
        else:
            sess_id = "_default"
        prev_main_cached = prev_main_cached_by_sess.get(sess_id, 0)
        prev_main_peak_cached = prev_main_peak_cached_by_sess.get(sess_id, 0)
        effective_prev_cached = max(prev_main_cached, prev_main_peak_cached)
        prev_main_compact_boundary = prev_main_cb_by_sess.get(sess_id, 0)
        cb = int(ev.get("compact_boundary") or 0)
        is_epoch_reset = bool(ev.get("compact_new_epoch")) or (
            cb > 0 and cb != prev_main_compact_boundary
        )
        prompt_shrank = effective_prev_cached >= 10_000 and pt > 0 and pt < int(effective_prev_cached * 0.7)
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
        raw_status_code = ev.get("status_code")
        status_code = int(raw_status_code) if raw_status_code is not None else 200
        if status_code == 0:
            state["upstream_errors"] += 1
        elif status_code >= 400:
            state["http_errors"] += 1
        raw_cache_drop = (
            (not non_main)
            and status_code == 200
            and pt > 0
            and (not baseline_reset)
            and effective_prev_cached >= 10_000
            and ct < int(effective_prev_cached * 0.7)
        )
        drop_reason = str(ev.get("cache_drop_reason") or "").strip()
        ttl_expired = (
            raw_cache_drop
            and (not drop_reason)
            and idle_sec is not None
            and idle_sec >= CACHE_TTL_IDLE_SECONDS
        )
        cache_drop = raw_cache_drop and (not ttl_expired)
        high_thoughts = th > max(300, cand * 2)
        seen_pts = seen_main_pts_by_sess.get(sess_id)
        if (
            cache_drop
            and drop_reason == "upstream_eviction"
            and ct > 0
            and seen_pts
            and any(ep >= 10_000 and abs(ep - ct) <= 16 for ep in seen_pts)
        ):
            effective_drop_reason = "upstream_replica_drift"
        else:
            effective_drop_reason = drop_reason
        is_upstream_drop = effective_drop_reason in ("upstream_eviction", "upstream_replica_drift")

        state["u_prompt"] += pt
        state["u_cached"] += ct
        state["u_uncached"] += uncached
        state["u_candidates"] += cand
        state["u_thoughts"] += th
        state["u_output"] += out_tok
        state["u_total"] += tot_tok
        if shaped:
            state["u_shaped"] += 1
        if ev.get("compacted"):
            state["compacted_turns"] += 1
        if ttl_expired:
            state["ttl_expired_turns"] += 1
        if cache_drop:
            state["cache_drops"] += 1
            if is_upstream_drop:
                state["upstream_cache_drops"] += 1
            if effective_drop_reason == "upstream_replica_drift":
                state["replica_drift_drops"] += 1
        if high_thoughts:
            state["high_thought_turns"] += 1
        sc = int(ev.get("stripped_count", 0))
        if sc > 0:
            state["prompt_strip_turns"] += 1
        state["prompt_strip_chars"] += int(ev.get("stripped_chars", 0))

        prov = _detect_provider(
            str(ev.get("host", "")),
            str(ev.get("path", "")),
            str(ev.get("model", "")),
        )
        pb = by_prov[prov]
        pb["turns"] += 1
        pb["prompt_tokens"] += pt
        pb["cached_tokens"] += ct
        pb["uncached_tokens"] += uncached
        pb["candidates_tokens"] += cand
        pb["thoughts_tokens"] += th
        pb["output_tokens"] += out_tok
        if ttl_expired:
            pb["ttl_expired_turns"] += 1
        if cache_drop:
            pb["cache_drops"] += 1
            if is_upstream_drop:
                pb["upstream_cache_drops"] += 1
            if effective_drop_reason == "upstream_replica_drift":
                pb["replica_drift_drops"] += 1
        mdl_name = str(ev.get("model", "")).removeprefix("models/").strip()
        if mdl_name:
            provider_models[prov].add(mdl_name)

        if non_main:
            state["helper_turns"] += 1
            pb["helper_turns"] += 1
        else:
            state["m_turns"] += 1
            pb["main_turns"] += 1
            pb["main_prompt_tokens"] += pt
            pb["main_cached_tokens"] += ct
            pb["main_uncached_tokens"] += uncached
            state["m_prompt"] += pt
            state["m_cached"] += ct
            state["m_uncached"] += uncached
            state["m_candidates"] += cand
            state["m_thoughts"] += th
            state["m_output"] += out_tok
            if cb > 0:
                prev_main_cb_by_sess[sess_id] = cb
            if baseline_reset or ttl_expired or (cache_drop and not is_upstream_drop):
                prev_main_cached_by_sess[sess_id] = ct
                prev_main_peak_cached_by_sess[sess_id] = ct
            elif cache_drop and is_upstream_drop:
                if ct > 0:
                    prev_main_cached_by_sess[sess_id] = ct
            else:
                prev_main_cached_by_sess[sess_id] = ct
                prev_main_peak_cached_by_sess[sess_id] = max(prev_main_peak_cached, ct)
            if pt > 0:
                pts_q = seen_main_pts_by_sess.get(sess_id)
                if pts_q is None:
                    pts_q = deque(maxlen=16)
                    seen_main_pts_by_sess[sess_id] = pts_q
                if not pts_q or pts_q[-1] != pt:
                    pts_q.append(pt)
            if ev_ts is not None:
                prev_main_ts_by_sess[sess_id] = ev_ts

        if idx >= recent_start:
            recent_q.append({
                **ev,
                "provider": prov,
                "uncached_tokens": uncached,
                "is_helper": helper,
                "is_checkpoint": is_checkpoint,
                "cache_drop": cache_drop,
                "cache_drop_reason": effective_drop_reason or ev.get("cache_drop_reason"),
                "replica_drift": effective_drop_reason == "upstream_replica_drift",
                "ttl_expired": ttl_expired,
                "idle_sec": round(idle_sec, 1) if idle_sec is not None else None,
                "high_thoughts": high_thoughts,
                "compacted": bool(ev.get("compacted")),
                "thought_signature_chars": int(ev.get("thought_signature_chars", 0)),
            })

    if gen > 0:
        with _METRICS_CACHE_LOCK:
            _USAGE_AGG_CACHE[resolved] = (gen, total_len, _clone_usage_agg_state(state))
    return state


def collect_metrics(
    config: Config,
    *,
    mitm_dir: Path | None = None,
    mitm_port: int = 8082,
) -> dict[str, Any]:
    """Collect CLI ledger, MITM proxy ledger/debug, and runtime health metrics."""
    cli_summary, recent_cli = _get_cli_metrics(config.ledger_path)

    m_dir = mitm_dir or (config.data_dir / "mitm")
    mitm_agg = _collect_mitm_ledger_agg(m_dir / "ledger.jsonl")
    mitm_raw_chars = mitm_agg["raw_chars"]
    mitm_out_chars = mitm_agg["out_chars"]
    mitm_tail_raw_chars = mitm_agg["tail_raw_chars"]
    mitm_tail_out_chars = mitm_agg["tail_out_chars"]
    mitm_chars_saved = max(0, mitm_raw_chars - mitm_out_chars + mitm_tail_raw_chars - mitm_tail_out_chars)
    mitm_tokens_saved = mitm_chars_saved // 4
    mitm_frozen_hits = mitm_agg["frozen_hits"]
    mitm_frozen_chars_saved = mitm_agg["frozen_chars_saved"]
    mitm_rewrites = mitm_agg["rewrites"]
    mitm_tail_rewrites = mitm_agg["tail_rewrites"]
    mitm_compactions = mitm_agg["compactions"]
    mitm_codex_chain_resets = mitm_agg["codex_chain_resets"]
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
    mitm_thought_sig_chars_latest = mitm_agg["thought_sig_chars_latest"]
    mitm_thought_sig_chars_max = mitm_agg["thought_sig_chars_max"]
    annotated_mitm = list(mitm_agg["recent"])

    usage_agg = _collect_usage_agg(m_dir / "usage.jsonl")
    u_turns = usage_agg["u_turns"]
    u_prompt = usage_agg["u_prompt"]
    u_cached = usage_agg["u_cached"]
    u_uncached = usage_agg["u_uncached"]
    u_candidates = usage_agg["u_candidates"]
    u_thoughts = usage_agg["u_thoughts"]
    u_output = usage_agg["u_output"]
    u_total = usage_agg["u_total"]
    u_shaped = usage_agg["u_shaped"]
    compacted_turns = usage_agg["compacted_turns"]
    m_turns = usage_agg["m_turns"]
    m_prompt = usage_agg["m_prompt"]
    m_cached = usage_agg["m_cached"]
    m_uncached = usage_agg["m_uncached"]
    m_candidates = usage_agg["m_candidates"]
    m_thoughts = usage_agg["m_thoughts"]
    m_output = usage_agg["m_output"]
    helper_turns = usage_agg["helper_turns"]
    cache_drops = usage_agg["cache_drops"]
    upstream_cache_drops = usage_agg["upstream_cache_drops"]
    replica_drift_drops = usage_agg["replica_drift_drops"]
    ttl_expired_turns = usage_agg["ttl_expired_turns"]
    high_thought_turns = usage_agg["high_thought_turns"]
    upstream_errors = usage_agg["upstream_errors"]
    http_errors = usage_agg["http_errors"]
    prompt_strip_turns = usage_agg["prompt_strip_turns"]
    prompt_strip_chars = usage_agg["prompt_strip_chars"]
    provider_models = usage_agg["provider_models"]
    annotated_usage = list(usage_agg["recent"])

    by_provider: dict[str, dict[str, Any]] = {}
    for prov in ("gemini", "codex"):
        mb = mitm_agg["by_provider"][prov]
        ub = usage_agg["by_provider"][prov]
        merged_b = dict(mb)
        for fld in (
            "turns",
            "main_turns",
            "helper_turns",
            "prompt_tokens",
            "cached_tokens",
            "uncached_tokens",
            "candidates_tokens",
            "thoughts_tokens",
            "output_tokens",
            "main_prompt_tokens",
            "main_cached_tokens",
            "main_uncached_tokens",
            "cache_drops",
            "upstream_cache_drops",
            "replica_drift_drops",
            "ttl_expired_turns",
        ):
            merged_b[fld] = ub[fld]
        merged_b["local_cache_drops"] = max(0, ub["cache_drops"] - ub["upstream_cache_drops"])
        by_provider[prov] = merged_b

    shaping_cfg = load_shaping_config(m_dir)
    quota_state = load_quota_state(m_dir)
    if not (m_dir / "quota_history.jsonl").is_file():
        from .quota_tracker import record_quota_history
        record_quota_history(m_dir, quota_state)
    quota_history = summarize_quota_history(_cached_load_quota_history(m_dir, QUOTA_HISTORY_FILENAME), quota_state)
    quota_auth = load_quota_auth(m_dir)
    quota_refresh_available = bool(quota_auth.get("host") and quota_auth.get("authorization"))

    codex_quota_state = load_codex_quota_state(m_dir)
    if not (m_dir / CODEX_QUOTA_HISTORY_FILENAME).is_file():
        record_codex_quota_history(m_dir, codex_quota_state)
    codex_quota_history = summarize_quota_history(_cached_load_quota_history(m_dir, CODEX_QUOTA_HISTORY_FILENAME), codex_quota_state)
    codex_quota_auth = load_codex_quota_auth(m_dir)
    codex_quota_refresh_available = bool(codex_quota_auth.get("authorization") or codex_quota_auth.get("cookie"))

    prompt_catalog = load_prompt_catalog(m_dir)
    codex_prompt_catalog = load_codex_prompt_catalog(m_dir)

    frozen_count = 0
    for store_name in ("frozen_prefixes.json", "compact_epochs.json"):
        frozen_count += _count_json_dict_keys(m_dir / store_name)

    plugin_dir = default_plugin_target_dir()
    plugin_installed, plugin_issues = _cached_validate_plugin(plugin_dir)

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
            "requests": mitm_agg["requests"],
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
                "upstream_cache_drops": upstream_cache_drops,
                "replica_drift_drops": replica_drift_drops,
                "local_cache_drops": max(0, cache_drops - upstream_cache_drops),
                "ttl_expired_turns": ttl_expired_turns,
                "high_thought_turns": high_thought_turns,
                "upstream_errors": upstream_errors,
                "http_errors": http_errors,
                "debug_upstream_errors": sum(
                    1 for ln in _read_tail_lines(m_dir / "debug.jsonl", limit=200) if ":: UPSTREAM-ERROR " in ln
                ),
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
                "recent": _annotate_and_merge_web_relay_turns(annotated_usage, config),
            },
        },
        "context_store": ContextStore(config.context_db_path).stats(),
    }


def render_dashboard_html() -> str:
    """Return the dashboard HTML page from ``static/dashboard.html``."""
    return _DASHBOARD_HTML_PATH.read_text(encoding="utf-8")


_RECENT_COLLAB_LOCK = threading.Lock()
_RECENT_COLLAB_DISPATCHES: dict[str, tuple[float, str]] = {}


def _dedup_collab_dispatch(relay_id: str, purpose: str, prompt_val: str, *, diff_hash: str = "") -> str:
    """Return existing task_id if an identical collab dispatch arrived recently or was already answered."""
    key = (
        f"{relay_id}|{purpose}|{diff_hash}|"
        f"{hashlib.sha256(prompt_val.encode('utf-8', errors='replace')).hexdigest()[:16]}"
    )
    now = time.monotonic()
    ttl = 600.0 if diff_hash else 2.5
    with _RECENT_COLLAB_LOCK:
        stale = [k for k, (ts, _) in _RECENT_COLLAB_DISPATCHES.items() if (now - ts) > 600.0]
        for k in stale:
            _RECENT_COLLAB_DISPATCHES.pop(k, None)
        prev = _RECENT_COLLAB_DISPATCHES.get(key)
        if prev and (now - prev[0]) <= ttl:
            return prev[1]
    return ""


def _remember_collab_dispatch(
    relay_id: str,
    purpose: str,
    prompt_val: str,
    task_id: str,
    *,
    diff_hash: str = "",
) -> None:
    if not task_id:
        return
    key = (
        f"{relay_id}|{purpose}|{diff_hash}|"
        f"{hashlib.sha256(prompt_val.encode('utf-8', errors='replace')).hexdigest()[:16]}"
    )
    with _RECENT_COLLAB_LOCK:
        _RECENT_COLLAB_DISPATCHES[key] = (time.monotonic(), task_id)


def _web_relay_base_dir(config: Config) -> Path | None:
    if (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip():
        return None
    return (Path(config.data_dir).expanduser().resolve() / "web_relay").resolve()


def _collab_base_dir(config: Config) -> Path | None:
    if (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip():
        return None
    return (Path(config.data_dir).expanduser().resolve() / "collab").resolve()


def _annotate_and_merge_web_relay_turns(
    annotated_usage: list[dict[str, Any]],
    config: Config,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    recent_usage = [dict(row) for row in reversed(annotated_usage[-40:])]
    rdir = _web_relay_base_dir(config)
    auto_logs = web_relay_store.list_auto_route_logs(limit=60, base_dir=rdir)
    tasks = web_relay_store.list_tasks(limit=40, base_dir=rdir)

    routed_logs: list[tuple[float, dict[str, Any]]] = []
    for lg in auto_logs:
        if not isinstance(lg, dict):
            continue
        route_val = str(lg.get("route") or "")
        if route_val not in ("web_relay", "web_relay_active") or not lg.get("injected"):
            continue
        lts = _parse_iso_ts(lg.get("ts"))
        if lts is not None:
            routed_logs.append((lts, lg))

    if routed_logs and recent_usage:
        usage_chron = [
            (_parse_iso_ts(row.get("ts")) or 0.0, row)
            for row in reversed(recent_usage)
            if not row.get("is_helper") and not row.get("is_web_relay")
        ]
        used_indices: set[int] = set()
        for lts, lg in reversed(routed_logs):
            for idx, (uts, row) in enumerate(usage_chron):
                if idx in used_indices:
                    continue
                win_max = max(30.0, (float(row.get("elapsed_ms") or 0) / 1000.0) + 15.0)
                if 0.0 <= (uts - lts) <= win_max:
                    used_indices.add(idx)
                    row["web_relay_routed"] = True
                    row["web_relay_model"] = str(lg.get("model") or "auto")
                    row["auto_route_reason"] = str(lg.get("reason") or "")
                    break

    if not tasks:
        return recent_usage

    wr_rows: list[dict[str, Any]] = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        ts = str(t.get("updated_at") or t.get("created_at") or "")
        created_ts = _parse_iso_ts(t.get("created_at") or ts) or 0.0
        matched_log: dict[str, Any] | None = None
        for lts, lg in routed_logs:
            if -5.0 <= (created_ts - lts) <= 90.0:
                matched_log = lg
                break
        req_model = str(t.get("model") or "auto").strip() or "auto"
        disp_model = web_relay_client.normalize_mode_display(str(t.get("model_display") or "").strip(), req_model)
        effort = str(t.get("effort") or "").strip()
        prompt_txt = str(t.get("prompt") or "")
        out_txt = str(t.get("display_text") or t.get("text") or "")
        wr_status = str(t.get("status") or "").strip()
        raw_http = str(t.get("http_status") or "").strip()
        http_num = int(raw_http) if raw_http.isdigit() else 0
        if wr_status in ("completed", "requires_input"):
            wr_status_code: int | None = http_num if 200 <= http_num < 600 else 200
        elif wr_status in ("running", "pending", "queued", ""):
            wr_status_code = None
        else:
            wr_status_code = http_num if http_num >= 400 else 0
        wr_rows.append(
            {
                "ts": ts,
                "provider": "web_relay",
                "is_web_relay": True,
                "is_helper": False,
                "turn_kind": "web_relay",
                "web_relay_status": wr_status,
                "web_relay_task_id": str(t.get("task_id") or ""),
                "web_relay_relay_id": str(t.get("relay_id") or ""),
                "web_relay_requested_model": req_model,
                "web_relay_effort": effort,
                "auto_routed": matched_log is not None,
                "auto_route_reason": str((matched_log or {}).get("reason") or ""),
                "model": disp_model or req_model,
                "status_code": wr_status_code,
                "error": None,
                "mitm_rewritten": False,
                "tail_rewritten": False,
                "cache_drop_reason": None,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "uncached_tokens": 0,
                "candidates_tokens": 0,
                "thoughts_tokens": 0,
                "output_tokens": 0,
                "prompt_chars": len(prompt_txt),
                "output_chars": len(out_txt),
                "elapsed_ms": int(round(float(t.get("elapsed") or 0.0) * 1000.0)),
                "prompt_preview": " ".join(prompt_txt.split())[:120],
            }
        )

    combined = recent_usage + wr_rows
    combined.sort(key=lambda r: _parse_iso_ts(r.get("ts")) or 0.0, reverse=True)
    return combined[:limit]


def _ts_epoch(val: Any) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        parsed = _parse_iso_ts(val)
        if parsed is not None:
            return parsed
        try:
            return float(val)
        except ValueError:
            return 0.0
    return 0.0


def _collect_web_relay_group_chat(rdir: Path, cdir: Path, *, limit: int = 15) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []

    # 1. Web Relay responses (and their triggering prompts) from task store
    try:
        tasks = web_relay_store.list_tasks(limit=40, base_dir=rdir)
    except Exception:
        tasks = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("task_id") or "")
        status = str(t.get("status") or "unknown")
        model = str(t.get("model") or "auto")
        effort = str(t.get("effort") or "")
        model_disp = str(t.get("model_display") or "")
        relay_id = str(t.get("relay_id") or "")
        purpose = "collab_relay" if t.get("collab_managed") else (relay_id or "web_relay")
        raw_prompt = str(t.get("prompt") or "").strip()
        prompt_prev = raw_prompt[:240] + ("..." if len(raw_prompt) > 240 else "")
        body = str(t.get("display_text") or t.get("text") or "").strip()
        if not body:
            err = str(t.get("error") or "").strip()
            if err:
                body = f"[Error] {err}"
            elif status == "running":
                body = "Waiting for Gemini Web Relay response..."
            else:
                body = f"(status: {status})"
        if len(body) > 4000:
            body = body[:4000] + "\n... [truncated]"
        ts_str = str(t.get("updated_at") or t.get("created_at") or "")
        # Prefer the exact wire model string (includes resolved @think=N) so the panel shows
        # the ACTUAL reasoning depth FrostByte requested, not just the alias tier.
        sent_model = str(t.get("sent_model") or "").strip()
        badge_model = (
            (f"{sent_model} · {effort}" if (sent_model and effort) else sent_model)
            or model_disp
            or (f"{model} · {effort}" if effort else model)
        )
        messages.append({
            "id": f"task:{tid}",
            "ts": _ts_epoch(ts_str),
            "ts_iso": ts_str,
            "sender_role": "web_relay",
            "sender_label": "Web Relay · Gemini",
            "model_tag": badge_model,
            "purpose": purpose,
            "status": status,
            "session_id": str(t.get("conversation_id") or tid),
            "prompt_preview": prompt_prev,
            "body": body,
        })

    # 2. Helper LLM routing decisions (auto_route.jsonl)
    try:
        route_logs = web_relay_store.list_auto_route_logs(limit=30, base_dir=rdir)
    except Exception:
        route_logs = []
    for idx, ev in enumerate(route_logs):
        if not isinstance(ev, dict):
            continue
        ts_str = str(ev.get("ts") or "")
        route = str(ev.get("route") or "local")
        reason = str(ev.get("reason") or "").strip()
        src = str(ev.get("router_model") or ev.get("source") or "helper_llm")
        helper_err = str(ev.get("helper_error") or "").strip()
        body_parts = [f"Route -> {route}"]
        if reason:
            body_parts.append(f"Reason: {reason}")
        if helper_err:
            body_parts.append(f"Helper error: {helper_err}")
        messages.append({
            "id": f"route:{ts_str}:{idx}",
            "ts": _ts_epoch(ts_str),
            "ts_iso": ts_str,
            "sender_role": "helper_llm",
            "sender_label": f"Helper LLM ({src})",
            "model_tag": str(ev.get("model") or ""),
            "purpose": "auto_route",
            "status": "routed" if route in ("web_relay", "forced_relay") else "local",
            "session_id": str(ev.get("fb_sid") or ev.get("session_id") or ""),
            "prompt_preview": str(ev.get("prompt_preview") or "")[:200],
            "body": " | ".join(body_parts),
        })

    # 3. Other engineers & Stage-2 gate from Shared Blackboard
    try:
        boards = collab_blackboard.list_blackboards(limit=20, base_dir=cdir)
    except Exception:
        boards = []
    for b in boards:
        if not isinstance(b, dict):
            continue
        sid = str(b.get("session_key") or "")
        ts_iso = str(b.get("updated_at_iso") or b.get("updated_at") or "")
        base_ts = _ts_epoch(ts_iso)
        goal = str(b.get("goal_summary") or "").strip()
        if goal:
            goal_ts_iso = str(b.get("created_at_iso") or ts_iso)
            goal_ts = _ts_epoch(goal_ts_iso)
            mod_files = [str(f) for f in (b.get("modified_files") or []) if f]
            suffix = f"\nModified: {', '.join(mod_files[:8])}" if mod_files else ""
            messages.append({
                "id": f"bb_goal:{sid}",
                "ts": max(0.0, goal_ts - 0.02),
                "ts_iso": goal_ts_iso,
                "sender_role": "main_engineer",
                "sender_label": "Main IDE Engineer",
                "model_tag": "Executor",
                "purpose": "task_goal",
                "status": "info",
                "session_id": sid,
                "prompt_preview": "",
                "body": goal[:1200] + suffix,
            })
        test_ev = b.get("last_test_summary")
        if isinstance(test_ev, dict) and test_ev.get("command"):
            verified = bool(test_ev.get("verified"))
            exit_code = test_ev.get("exit_code")
            cmd = str(test_ev.get("command") or "")
            summary = str(test_ev.get("summary") or "").strip()
            ev_ts = str(test_ev.get("updated_at_iso") or test_ev.get("ts") or ts_iso)
            ev_epoch = _ts_epoch(ev_ts) if ev_ts else max(0.0, base_ts - 0.01)
            messages.append({
                "id": f"bb_test:{sid}:{ev_ts}",
                "ts": ev_epoch,
                "ts_iso": ev_ts,
                "sender_role": "main_engineer",
                "sender_label": "Main IDE Engineer",
                "model_tag": "Test Runner",
                "purpose": "test_evidence",
                "status": "verified" if verified else "failed",
                "session_id": sid,
                "prompt_preview": "",
                "body": f"$ {cmd} -> exit={exit_code} ({'VERIFIED' if verified else 'FAILED'})\n{summary}".strip(),
            })
        consensus = str(b.get("consensus") or "").strip()
        verdict = str(b.get("last_review_verdict") or "").strip()
        if consensus in ("approved", "fix_needed") or verdict:
            gate_ts_iso = str(b.get("review_updated_at_iso") or ts_iso)
            messages.append({
                "id": f"bb_gate:{sid}",
                "ts": _ts_epoch(gate_ts_iso),
                "ts_iso": gate_ts_iso,
                "sender_role": "orchestrator",
                "sender_label": "Stage-2 Consensus Gate",
                "model_tag": consensus or "pending",
                "purpose": "consensus",
                "status": consensus or "info",
                "session_id": sid,
                "prompt_preview": "",
                "body": verdict or f"Consensus: {consensus}",
            })

    messages.sort(key=lambda m: (float(m.get("ts") or 0.0), str(m.get("id") or "")), reverse=True)
    return messages[:max(1, int(limit))]


def _collect_web_relay_status(config: Config) -> dict[str, Any]:
    rdir = _web_relay_base_dir(config)
    active_acct_id = web_relay_store.get_active_account_id(base_dir=rdir)
    accounts = web_relay_store.list_accounts(base_dir=rdir)
    state = web_relay_store.load_state(base_dir=rdir, account_id=active_acct_id)
    cookie_str = web_relay_store.load_cookie(base_dir=rdir, account_id=active_acct_id)
    usage = web_relay_store.summarize_account_usage(state)
    usage_totals = {
        "accounts_count": len(accounts),
        "logged_in_accounts": sum(1 for a in accounts if a.get("logged_in")),
        "total_requests": sum(int((a.get("usage") or {}).get("total_requests") or 0) for a in accounts),
        "pro_requests": sum(int((((a.get("usage") or {}).get("by_model") or {}).get("pro") or {}).get("requests") or 0) for a in accounts),
        "fast_requests": sum(int((((a.get("usage") or {}).get("by_model") or {}).get("fast") or {}).get("requests") or 0) for a in accounts),
        "auto_requests": sum(int((((a.get("usage") or {}).get("by_model") or {}).get("auto") or {}).get("requests") or 0) for a in accounts),
        "est_total_tokens": sum(int((a.get("usage") or {}).get("est_total_tokens") or 0) for a in accounts),
        "rate_limited_accounts": sum(1 for a in accounts if a.get("quota_status") == "rate_limited"),
    }
    health = (
        web_relay_client.check_cookie_health(web_relay_client.cookie_to_dict(cookie_str))
        if cookie_str
        else {
            "has_1psid": False,
            "has_1psidts": False,
            "has_sid": False,
            "cookie_count": 0,
            "healthy": False,
        }
    )
    best_model, best_effort = web_relay_client.pick_best_account_model(state)
    models = state.get("available_models") or []
    relays_raw = web_relay_store.list_relays(base_dir=rdir)
    relays = [
        {
            "relay_id": str(r.get("relay_id") or ""),
            "relay_enabled": bool(r.get("relay_enabled")),
            "subagent_id": str(r.get("subagent_id") or ""),
            "model": str(r.get("model") or ""),
            "effort": str(r.get("effort") or ""),
            "updated_at": str(r.get("updated_at") or ""),
        }
        for r in relays_raw[:20]
    ]
    cdir = _collab_base_dir(config)
    policy = smart_router.normalize_route_policy(
        state.get("auto_route_policy"),
        auto_route_enabled=state.get("auto_route"),
    )
    return {
        "ok": True,
        "active_account_id": active_acct_id,
        "accounts": accounts,
        "usage": usage,
        "usage_totals": usage_totals,
        "logged_in": bool(state.get("logged_in")),
        "has_cookie": bool(cookie_str),
        "account_email": str(state.get("account_email") or ""),
        "account_locale": str(state.get("account_locale") or ""),
        "authuser": str(state.get("authuser") or "0"),
        "synced_at": str(state.get("synced_at") or ""),
        "last_error": str(state.get("last_error") or ""),
        "cookie_health": state.get("cookie_health") if (state.get("logged_in") and isinstance(state.get("cookie_health"), dict)) else health,
        "recommended": {"model": best_model, "effort": best_effort},
        "auto_route": bool(state.get("auto_route")),
        "auto_route_policy": policy,
        "auto_route_model": str(state.get("auto_route_model") or "auto"),
        "min_web_model": str(state.get("min_web_model") or ""),
        "max_web_model": str(state.get("max_web_model") or ""),
        "min_web_effort": str(state.get("min_web_effort") or ""),
        "max_web_effort": str(state.get("max_web_effort") or ""),
        "auto_route_log_path": str(web_relay_store.auto_route_log_path(rdir)),
        "auto_route_logs": web_relay_store.list_auto_route_logs(limit=30, base_dir=rdir),
        "collab": collab_blackboard.summarize_collab_stats(base_dir=cdir),
        "models": models,
        "relays": relays,
        "group_chat": _collect_web_relay_group_chat(rdir, cdir),
        "browser_login": web_relay_cdp.get_browser_login_status(),
        "relay_transport": web_relay_client._relay_transport_mode(),
        "sidecar": {
            "enabled": web_relay_client._relay_transport_mode() == "sidecar",
            "url": str(state.get("sidecar_url") or ""),
            "port": int(state.get("sidecar_port") or 0),
            "default_model": str(state.get("sidecar_default_model") or ""),
        },
        "relay_health": relay_health.get_relay_health_status(
            relay_dir=rdir,
            collab_dir=cdir,
            data_dir=config.data_dir,
        ),
    }


def _collect_office_state(
    config: Config,
    *,
    mitm_dir: Path | None = None,
    mitm_port: int = 8082,
) -> dict[str, Any]:
    rdir = _web_relay_base_dir(config)
    cdir = _collab_base_dir(config)
    m_dir = mitm_dir or (config.data_dir / "mitm")
    active_acct_id = web_relay_store.get_active_account_id(base_dir=rdir)
    state = web_relay_store.load_state(base_dir=rdir, account_id=active_acct_id)
    tasks = web_relay_store.list_tasks(limit=20, base_dir=rdir)
    route_logs = web_relay_store.list_auto_route_logs(limit=20, base_dir=rdir)
    boards = collab_blackboard.list_blackboards(limit=10, base_dir=cdir)

    # Read recent MITM usage turns (fast tail read — zero static fallback values)
    usage_tail: list[dict[str, Any]] = []
    for raw_line in _read_tail_lines(m_dir / "usage.jsonl", limit=25):
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            item = json.loads(raw_line)
            if isinstance(item, dict):
                usage_tail.append(item)
        except Exception:
            continue
    latest_main_turn: dict[str, Any] = {}
    latest_helper_turn: dict[str, Any] = {}
    for ev in reversed(usage_tail):
        t_kind = str(ev.get("turn_kind") or "")
        ev_model = str(ev.get("model") or "")
        ev_ml = ev_model.lower()
        is_hlp = (
            bool(ev.get("is_helper"))
            if ("is_helper" in ev and "flash-lite" not in ev_ml and "sonar" not in ev_ml)
            else is_ide_helper_turn(
                int(ev.get("messages") or 0),
                ev_model,
                ev.get("thinking_level_req"),
            )
        )
        if not latest_helper_turn and is_hlp:
            latest_helper_turn = ev
        if not latest_main_turn and not is_hlp and t_kind != "checkpoint":
            latest_main_turn = ev
        if latest_main_turn and latest_helper_turn:
            break

    now = time.time()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    boot_ts = _SERVER_STARTED_AT
    latest_board = boards[0] if boards else {}
    session_id = str(latest_board.get("session_key") or "")
    board_ts_iso = str(latest_board.get("updated_at_iso") or latest_board.get("updated_at") or "")
    board_epoch = _ts_epoch(board_ts_iso) if board_ts_iso else 0.0
    board_age = max(0.0, now - board_epoch) if board_epoch else 9999.0
    board_fresh = bool(board_epoch >= boot_ts and board_age <= 15.0)

    # 1. Main IDE Engineer (real MITM turn + blackboard telemetry)
    main_model = str(latest_main_turn.get("model") or "")
    if not main_model:
        try:
            fat = _detect_active_fat_sessions(m_dir)
            if fat:
                main_model = str(next(iter(fat.values())).get("model") or "")
        except Exception:
            main_model = ""
    main_provider = _detect_provider(model=main_model) if main_model else ""
    main_prompt_tok = int(latest_main_turn.get("prompt_tokens") or 0)
    main_cached_tok = int(latest_main_turn.get("cached_tokens") or 0)
    main_out_tok = int(latest_main_turn.get("output_tokens") or latest_main_turn.get("candidates_tokens") or 0)
    main_tokens = main_prompt_tok + main_out_tok
    main_cache_ratio = round(main_cached_tok / main_prompt_tok, 3) if main_prompt_tok > 0 else 0.0
    main_elapsed_ms = int(latest_main_turn.get("elapsed_ms") or 0)
    main_turn_ts = _ts_epoch(str(latest_main_turn.get("ts") or "")) if latest_main_turn.get("ts") else 0.0
    main_turn_age = max(0.0, now - main_turn_ts) if main_turn_ts else 9999.0
    main_turn_fresh = bool(main_turn_ts >= boot_ts and main_turn_age <= 15.0)

    last_test = latest_board.get("last_test_summary") if isinstance(latest_board.get("last_test_summary"), dict) else {}
    mod_files = [str(f) for f in (latest_board.get("modified_files") or []) if f]
    test_ts_iso = str(last_test.get("updated_at_iso") or last_test.get("ts") or "")
    test_epoch = _ts_epoch(test_ts_iso) if test_ts_iso else 0.0
    test_age = max(0.0, now - test_epoch) if test_epoch else 9999.0
    test_fresh = bool(test_epoch >= boot_ts and test_age <= 16.0)
    main_reporting = bool(
        (test_fresh and test_age > 5.0 and last_test.get("verified"))
        or (main_turn_fresh and main_turn_age > 6.0 and not (board_fresh and mod_files and board_age <= 8.0) and not test_fresh)
    )
    if main_reporting:
        main_state = "reporting"
    elif test_fresh:
        main_state = "verified_ok" if last_test.get("verified") else "error_check"
    elif (board_fresh and mod_files) or main_turn_fresh:
        main_state = "coding"
    else:
        main_state = "idle"

    if main_state == "reporting":
        if test_fresh and last_test.get("command"):
            main_bubble = f"Presenting: {last_test.get('summary') or last_test.get('command')} (exit={last_test.get('exit_code')})"
        elif mod_files:
            main_bubble = f"Presenting {mod_files[-1]} -> Boss"
        else:
            main_bubble = f"Reporting to Boss ({main_model or 'IDE'})"
    elif main_state in ("verified_ok", "error_check") and last_test.get("command"):
        main_bubble = f"{last_test.get('summary') or last_test.get('command')} (exit={last_test.get('exit_code')})"
    elif main_state == "coding" and mod_files:
        main_bubble = f"Editing {mod_files[-1]}"
    elif main_state == "coding" and main_model:
        main_bubble = f"Generating ({main_model})"
    else:
        main_bubble = "Standby · Relaxing"

    # 2. Helper LLM (real auto-route + helper turn telemetry)
    latest_route = route_logs[0] if route_logs else {}
    route_ts_iso = str(latest_route.get("ts") or "")
    route_epoch = _ts_epoch(route_ts_iso) if route_ts_iso else 0.0
    route_age = max(0.0, now - route_epoch) if route_epoch else 9999.0
    route_fresh = bool(route_epoch >= boot_ts and route_age <= 10.0)
    route_val = str(latest_route.get("route") or "local")
    route_target = "web_relay" if route_val in ("web_relay", "forced_relay") else "main_ide"
    needs_ctx = str(latest_board.get("needs_context") or "").strip()
    helper_model = str(
        latest_route.get("model")
        or latest_helper_turn.get("model")
        or state.get("auto_route_model")
        or ""
    )
    helper_policy = smart_router.normalize_route_policy(
        state.get("auto_route_policy"),
        auto_route_enabled=state.get("auto_route"),
    )
    helper_elapsed_ms = int(latest_helper_turn.get("elapsed_ms") or 0)
    if route_fresh:
        helper_state = "routing"
    elif needs_ctx and board_fresh:
        helper_state = "fetching_file"
    else:
        helper_state = "idle"

    if helper_state == "routing" and latest_route:
        helper_bubble = f"Route -> {route_val} ({latest_route.get('reason') or 'auto'})"
    elif helper_state == "fetching_file":
        helper_bubble = f"Reading {needs_ctx[:60]}"
    else:
        helper_bubble = "Standby · Ready"

    # 3. Web Relay (real login, account, quota, task telemetry)
    logged_in = web_relay_client.relay_ready_for_dispatch(state, rdir)
    running_tasks = [t for t in tasks if isinstance(t, dict) and t.get("status") == "running"]
    latest_task = running_tasks[0] if running_tasks else (tasks[0] if tasks else {})
    task_ts_iso = str(latest_task.get("updated_at") or latest_task.get("created_at") or "")
    task_epoch = _ts_epoch(task_ts_iso) if task_ts_iso else 0.0
    task_age = max(0.0, now - task_epoch) if task_epoch else 9999.0
    task_fresh = bool(task_epoch >= boot_ts and task_age <= 16.0)
    consensus = str(latest_board.get("consensus") or "")
    if not logged_in and not running_tasks:
        wr_state = "disconnected"
    elif running_tasks:
        wr_state = "reviewing"
    elif task_fresh and latest_task.get("status") == "completed":
        wr_state = "verdict_sent"
    else:
        wr_state = "standby"

    wr_usage = web_relay_store.summarize_account_usage(state)
    wr_model = str(latest_task.get("model") or state.get("min_web_model") or "")
    wr_effort = str(latest_task.get("effort") or state.get("min_web_effort") or "")
    wr_purpose = str(latest_task.get("relay_id") or ("collab" if latest_task.get("collab_managed") else "web_relay"))
    if wr_state == "reviewing":
        wr_bubble = f"Reviewing ({wr_model or 'auto'} · {wr_effort or 'default'})..."
    elif wr_state == "verdict_sent" and latest_task.get("display_text"):
        wr_bubble = str(latest_task.get("display_text") or "").strip().splitlines()[0][:90]
    elif wr_state == "standby":
        wr_bubble = f"Standby · {wr_usage.get('total_requests', 0)} reqs" if wr_usage.get("total_requests") else "Standby · Logged in"
    else:
        wr_bubble = "Disconnected"

    # 4. Spatial Zones & Active Handover Choreography
    if main_state == "reporting":
        main_loc = "boss_room"
    elif main_state in ("coding", "testing", "verified_ok", "error_check"):
        main_loc = "workshop"
    elif wr_state == "verdict_sent" or (helper_state == "routing" and route_target == "main_ide"):
        main_loc = "handover_counter"
    else:
        main_loc = "rest_room"

    if helper_state == "fetching_file":
        helper_loc = "file_cabinet"
    elif helper_state == "routing":
        helper_loc = "review_room" if route_target == "web_relay" else "handover_counter"
    else:
        helper_loc = "rest_room"

    if wr_state == "disconnected":
        wr_loc = "review_room"
    elif wr_state == "verdict_sent":
        wr_loc = "boss_room" if (task_age > 6.0 and consensus == "approved") else "handover_counter"
    elif wr_state == "reviewing":
        wr_loc = "review_room"
    else:
        wr_loc = "rest_room"

    boss_receiving = (main_loc == "boss_room" or wr_loc == "boss_room")
    boss_active = bool(board_fresh or route_fresh or (main_turn_fresh and main_turn_age <= 6.0))
    boss_prompt = str(latest_board.get("last_user_prompt") or "").strip()
    if boss_receiving:
        boss_state = "reviewing_report"
        boss_bubble = "Reviewing presentation..."
    elif boss_active:
        boss_state = "dispatching"
        boss_bubble = boss_prompt[:80] if boss_prompt else "Sending prompt..."
    else:
        boss_state = "idle"
        boss_bubble = "Standby · Boss Office"

    if helper_state == "routing":
        active_handover = {
            "active": True,
            "from": "helper",
            "to": route_target,
            "kind": "prompt_dispatch",
            "label": f"Handover -> {route_target}",
        }
    elif helper_state == "fetching_file":
        active_handover = {
            "active": True,
            "from": "helper",
            "to": "web_relay",
            "kind": "context_slice",
            "label": f"Searching Cabinet: {needs_ctx[:36]}",
        }
    elif boss_receiving:
        presenter = "main_ide" if main_loc == "boss_room" else "web_relay"
        active_handover = {
            "active": True,
            "from": presenter,
            "to": "boss",
            "kind": "report_presentation",
            "label": "Presenting Result -> Boss",
        }
    elif wr_state == "verdict_sent":
        active_handover = {
            "active": True,
            "from": "web_relay",
            "to": "main_ide",
            "kind": "lgtm_signoff" if consensus == "approved" else "fix_plan",
            "label": "LGTM Sign-off" if consensus == "approved" else "FIX_PLAN Handover",
        }
    else:
        active_handover = {"active": False, "from": "", "to": "", "kind": "", "label": ""}

    proxy_online = _is_port_open("127.0.0.1", mitm_port, timeout=0.05)

    def _idle_meta(last_ep: float, phase_offset: float) -> tuple[float, str]:
        ref_ep = max(boot_ts, last_ep if last_ep >= boot_ts else 0.0)
        idle_s = round(max(0.0, now - ref_ep), 1)
        if idle_s < 18.0:
            return idle_s, "lounge"
        slot = (idle_s + phase_offset) % 60.0
        if slot < 22.0:
            return idle_s, "lounge"
        if slot < 38.0:
            return idle_s, "desk_check"
        if slot < 49.0:
            return idle_s, "pantry_coffee"
        return idle_s, ("whiteboard_glance" if phase_offset < 30.0 else "lounge")

    main_last_ep = max(
        board_epoch if board_epoch >= boot_ts else 0.0,
        test_epoch if test_epoch >= boot_ts else 0.0,
        main_turn_ts if main_turn_ts >= boot_ts else 0.0,
    )
    helper_last_ep = max(
        route_epoch if route_epoch >= boot_ts else 0.0,
        board_epoch if (board_epoch >= boot_ts and needs_ctx) else 0.0,
    )
    wr_last_ep = task_epoch if task_epoch >= boot_ts else 0.0

    main_idle_s, main_rest_act = _idle_meta(main_last_ep, 0.0) if main_loc == "rest_room" else (0.0, "active")
    helper_idle_s, helper_rest_act = _idle_meta(helper_last_ep, 20.0) if helper_loc == "rest_room" else (0.0, "active")
    wr_idle_s, wr_rest_act = _idle_meta(wr_last_ep, 38.0) if (wr_loc == "rest_room" and wr_state == "standby") else (0.0, "active")

    _rest_labels = {
        "desk_check": "Standby · Desk Check",
        "pantry_coffee": "Standby · Getting Coffee",
        "whiteboard_glance": "Standby · Checking Notes",
    }
    if main_loc == "rest_room" and main_rest_act in _rest_labels:
        main_bubble = _rest_labels[main_rest_act]
    if helper_loc == "rest_room" and helper_rest_act in _rest_labels:
        helper_bubble = _rest_labels[helper_rest_act]
    if wr_loc == "rest_room" and wr_rest_act in _rest_labels:
        wr_bubble = _rest_labels[wr_rest_act]

    return {
        "ok": True,
        "ts": now_iso,
        "session_id": session_id,
        "agents": {
            "boss": {
                "state": boss_state,
                "location": "boss_room",
                "bubble": boss_bubble,
                "session_count": len(boards),
                "prompt_age_s": round(board_age, 1) if board_epoch > 0 else None,
                "updated_at": board_ts_iso or route_ts_iso,
            },
            "main_ide": {
                "state": main_state,
                "location": main_loc,
                "rest_activity": main_rest_act,
                "idle_seconds": main_idle_s,
                "bubble": main_bubble,
                "model": main_model,
                "provider": main_provider,
                "tokens_total": main_tokens,
                "cache_ratio": main_cache_ratio,
                "elapsed_ms": main_elapsed_ms,
                "active_files": mod_files[:8],
                "last_test": {
                    "command": str(last_test.get("command") or ""),
                    "exit_code": last_test.get("exit_code"),
                    "verified": bool(last_test.get("verified")),
                } if last_test else {},
                "updated_at": board_ts_iso or str(latest_main_turn.get("ts") or ""),
            },
            "helper": {
                "state": helper_state,
                "location": helper_loc,
                "rest_activity": helper_rest_act,
                "idle_seconds": helper_idle_s,
                "bubble": helper_bubble,
                "model": helper_model,
                "route_policy": helper_policy,
                "routes_count": len(route_logs),
                "elapsed_ms": helper_elapsed_ms,
                "target": route_target,
                "context_file": needs_ctx[:120],
                "updated_at": route_ts_iso,
            },
            "web_relay": {
                "state": wr_state,
                "location": wr_loc,
                "rest_activity": wr_rest_act,
                "idle_seconds": wr_idle_s,
                "logged_in": logged_in,
                "account_id": active_acct_id,
                "model": wr_model,
                "effort": wr_effort,
                "purpose": wr_purpose,
                "consensus": consensus,
                "usage": wr_usage,
                "bubble": wr_bubble,
                "updated_at": task_ts_iso,
            },
        },
        "telemetry": {
            "proxy_port": int(mitm_port),
            "proxy_online": proxy_online,
            "requests_recent": len(usage_tail),
            "running_tasks": len(running_tasks),
            "total_tasks": len(tasks),
            "boards_count": len(boards),
            "routes_count": len(route_logs),
            "tokens_last": main_tokens,
            "cache_ratio": main_cache_ratio,
        },
        "active_handover": active_handover,
        "active_links": [
            {"from": "helper", "to": route_target, "kind": "route", "active": route_fresh},
            {"from": "web_relay", "to": "main_ide", "kind": "verdict", "active": wr_state in ("reviewing", "verdict_sent")},
        ],
    }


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
            if path == "/api/web-relay":
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path == "/api/office-state":
                self._send_json(HTTPStatus.OK, _collect_office_state(config, mitm_dir=m_dir, mitm_port=mitm_port))
                return
            if path == "/api/collab/status":
                cdir = _collab_base_dir(config)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "stats": collab_blackboard.summarize_collab_stats(base_dir=cdir),
                        "boards": collab_blackboard.list_blackboards(limit=20, base_dir=cdir),
                    },
                )
                return
            if path == "/api/collab/budget":
                from . import budget_report

                cdir = _collab_base_dir(config)
                rep = budget_report.build_budget_report(base_dir=cdir, limit=20)
                self._send_json(HTTPStatus.OK, {"ok": True, **rep})
                return
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")

        def _read_json_body(self, *, max_bytes: int = 65536) -> dict[str, Any] | None:
            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length"})
                return None
            if content_length < 0 or content_length > max_bytes:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Payload out of bounds"})
                return None
            raw = self.rfile.read(content_length) if content_length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON"})
                return None
            if not isinstance(body, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Expected JSON object"})
                return None
            return body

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
            if path == "/api/web-relay/accounts/select":
                body = self._read_json_body(max_bytes=16384)
                if body is None:
                    return
                rdir = _web_relay_base_dir(config)
                acct_id = str(body.get("account_id") or "").strip()
                try:
                    web_relay_store.set_active_account(acct_id, base_dir=rdir)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path == "/api/web-relay/accounts/add":
                body = self._read_json_body(max_bytes=16384)
                if body is None:
                    return
                rdir = _web_relay_base_dir(config)
                acct_id = str(body.get("account_id") or "").strip()
                label = str(body.get("label") or "").strip()
                authuser = str(body.get("authuser") or "0").strip() or "0"
                activate = bool(body.get("activate", True))
                try:
                    web_relay_store.create_or_update_account(
                        acct_id,
                        label=label,
                        authuser=authuser,
                        activate=activate,
                        base_dir=rdir,
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path == "/api/web-relay/accounts/delete":
                body = self._read_json_body(max_bytes=16384)
                if body is None:
                    return
                rdir = _web_relay_base_dir(config)
                acct_id = str(body.get("account_id") or "").strip()
                try:
                    web_relay_store.delete_account(acct_id, base_dir=rdir)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path == "/api/web-relay/browser-login":
                body = self._read_json_body(max_bytes=16384)
                if body is None:
                    return
                rdir = _web_relay_base_dir(config)
                authuser = str(body.get("authuser") or "0").strip() or "0"
                raw_acct = str(body.get("account_id") or "").strip()
                try:
                    active_acct = web_relay_store.get_active_account_id(base_dir=rdir)
                    acct_id = web_relay_store.validate_account_id(raw_acct) if raw_acct else active_acct
                    cdp_kw: dict[str, Any] = {"authuser": authuser, "base_dir": rdir}
                    if raw_acct and acct_id != active_acct:
                        cdp_kw["account_id"] = acct_id
                    web_relay_cdp.start_browser_login(**cdp_kw)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path == "/api/web-relay/browser-cancel":
                web_relay_cdp.cancel_browser_login()
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path == "/api/web-relay/login":
                body = self._read_json_body(max_bytes=262144)
                if body is None:
                    return
                rdir = _web_relay_base_dir(config)
                raw_cookie = str(body.get("cookie") or "").strip()
                authuser = str(body.get("authuser") or "0").strip() or "0"
                verify = bool(body.get("verify", True))
                raw_acct = str(body.get("account_id") or "").strip()
                try:
                    active_acct = web_relay_store.get_active_account_id(base_dir=rdir)
                    acct_id = web_relay_store.validate_account_id(raw_acct) if raw_acct else active_acct
                    if raw_cookie:
                        parsed = web_relay_client.parse_cookie_input(raw_cookie)
                        web_relay_store.save_cookie(parsed, base_dir=rdir, account_id=acct_id)
                    else:
                        parsed = web_relay_store.load_cookie(base_dir=rdir, account_id=acct_id)
                    if not parsed:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "No cookie provided and no saved cookie found."},
                        )
                        return
                    if verify:
                        if raw_acct and acct_id != active_acct:
                            web_relay_client.sync_session(parsed, authuser=authuser, account_id=acct_id, base_dir=rdir)
                        else:
                            web_relay_client.sync_session(parsed, authuser=authuser, base_dir=rdir)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path == "/api/web-relay/models/refresh":
                body = self._read_json_body(max_bytes=16384) or {}
                rdir = _web_relay_base_dir(config)
                raw_acct = str(body.get("account_id") or "").strip()
                try:
                    acct_id = web_relay_store.validate_account_id(raw_acct) if raw_acct else web_relay_store.get_active_account_id(base_dir=rdir)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                state = web_relay_store.load_state(base_dir=rdir, account_id=acct_id)
                cookie_str = web_relay_store.load_cookie(base_dir=rdir, account_id=acct_id)
                if not cookie_str:
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {"ok": False, "error": "Not logged in. Sign in via browser or paste a cookie first."},
                    )
                    return
                try:
                    models = web_relay_client.fetch_available_models(
                        cookie_str=cookie_str,
                        bl=str(state.get("bl") or web_relay_client.DEFAULT_BL),
                        f_sid=str(state.get("f_sid") or ""),
                        snlm0e=str(state.get("snlm0e") or ""),
                        rpc_prefix=web_relay_client.normalize_rpc_prefix(
                            str(state.get("rpc_prefix") or web_relay_client.DEFAULT_RPC_PREFIX)
                        ),
                    )
                    if models:
                        web_relay_store.update_state({"available_models": models}, base_dir=rdir, account_id=acct_id)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path == "/api/web-relay/auto-route":
                body = self._read_json_body(max_bytes=16384)
                if body is None:
                    return
                rdir = _web_relay_base_dir(config)
                patch: dict[str, Any] = {}
                if "auto_route_policy" in body:
                    raw_pol = str(body.get("auto_route_policy") or "smart").strip().lower()
                    if raw_pol not in smart_router.VALID_ROUTE_POLICIES:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid policy: {raw_pol}"})
                        return
                    patch["auto_route_policy"] = raw_pol
                    if "auto_route" not in body:
                        patch["auto_route"] = raw_pol != "off"
                if "auto_route" in body:
                    en = bool(body.get("auto_route"))
                    patch["auto_route"] = en
                    if not en:
                        patch["auto_route_policy"] = "off"
                    elif patch.get("auto_route_policy") in (None, "off"):
                        cur_st = web_relay_store.load_state(base_dir=rdir)
                        prev_pol = str(cur_st.get("auto_route_policy") or "").strip().lower()
                        patch["auto_route_policy"] = prev_pol if prev_pol in ("smart", "conservative", "aggressive") else "smart"
                if "auto_route_model" in body:
                    patch["auto_route_model"] = str(body.get("auto_route_model") or "auto").strip() or "auto"
                allowed_models = {"", "auto", "fast", "hydrogen-thinking", "hydrogen-thinking-high", "flash-lite", "fast-dynamic", "flash-plus", "pro", "thinking", "ultra"}
                for fld in ("min_web_model", "max_web_model"):
                    if fld in body:
                        val = str(body.get(fld) or "").strip().lower()
                        if val not in allowed_models:
                            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid {fld}: {val}"})
                            return
                        patch[fld] = val
                allowed_efforts = {"", "auto", "low", "medium", "high", "max"}
                for fld in ("min_web_effort", "max_web_effort"):
                    if fld in body:
                        val = str(body.get(fld) or "").strip().lower()
                        if val not in allowed_efforts:
                            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid {fld}: {val}"})
                            return
                        patch[fld] = val
                if patch:
                    web_relay_store.update_state(patch, base_dir=rdir)
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path == "/api/collab/dispatch":
                body = self._read_json_body(max_bytes=65536)
                if body is None:
                    return
                prompt_val = str(body.get("prompt") or "").strip()
                if not prompt_val:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "prompt is required"})
                    return
                rdir = _web_relay_base_dir(config)
                cdir = _collab_base_dir(config)
                job = dict(body)
                if not job.get("relay_dir") and rdir is not None:
                    job["relay_dir"] = str(rdir)
                if not job.get("collab_dir") and cdir is not None:
                    job["collab_dir"] = str(cdir)
                if not job.get("mitm_dir"):
                    job["mitm_dir"] = str((Path(config.data_dir).expanduser().resolve() / "mitm"))
                eff_rdir = Path(job["relay_dir"]) if job.get("relay_dir") else rdir
                eff_relay_id = str(job.get("relay_id") or job.get("session_key") or "default")
                if job.get("cwd") and not eff_relay_id.startswith("ws_"):
                    eff_relay_id = smart_router.build_collab_relay_id(eff_relay_id, workspace_cwd=str(job["cwd"]))
                job["relay_id"] = eff_relay_id
                eff_purpose = str(job.get("purpose") or "qa")
                if eff_purpose in ("mid_task_check", "post_fix_review"):
                    try:
                        sess_k = collab_blackboard.validate_session_key(str(job.get("session_key") or "default"))
                        bpath, _ = collab_blackboard._board_paths(sess_k, cdir)
                        if bpath.is_file():
                            board_now = collab_blackboard.load_blackboard(sess_k, base_dir=cdir)
                            cur_dh = ""
                            if job.get("cwd"):
                                cur_dh = smart_router.compute_git_diff_hash(Path(str(job["cwd"])))
                            if collab_blackboard.is_diff_approved(board_now, cur_dh):
                                self._send_json(
                                    HTTPStatus.OK,
                                    {
                                        "ok": True,
                                        "skipped": True,
                                        "status": "approved",
                                        "reason": "consensus_approved",
                                    },
                                )
                                return
                    except Exception:
                        pass
                eff_diff_hash = str(job.get("diff_hash") or "").strip()
                task_id = str(job.get("task_id") or "").strip()
                # Pre-execution plan jobs driven by the Thinking Engineers debate
                # engine schedule their own one-shot provider turns. Pre-creating a
                # raw Web Relay task here would orphan it (the debate path never
                # consumes job["task_id"]), wasting a call and stalling revision
                # rounds. Hand the job straight to run_collab_job and report the
                # existing `prespin_pending` marker so callers do not double-dispatch.
                from . import debate_engine

                debate_plan_job = (
                    eff_purpose in ("plan", "hybrid_pack")
                    and not task_id
                    and (
                        job.get("debate_enabled") is True
                        or (job.get("debate_enabled") is None and debate_engine.debate_enabled())
                    )
                )
                if debate_plan_job:
                    smart_router.trigger_collab_job_thread(job)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "task_id": "prespin_pending", "status": "running", "debate_managed": True},
                    )
                    return
                if not task_id:
                    dup_tid = _dedup_collab_dispatch(eff_relay_id, eff_purpose, prompt_val, diff_hash=eff_diff_hash)
                    if dup_tid:
                        existing_t = web_relay_store.load_task(dup_tid, base_dir=eff_rdir)
                        existing_st = str(existing_t.get("status") or "") if isinstance(existing_t, dict) else ""
                        if existing_st in ("running", "completed", "done"):
                            self._send_json(
                                HTTPStatus.OK,
                                {"ok": True, "task_id": dup_tid, "status": existing_st, "deduplicated": True},
                            )
                            return
                    task = web_relay_client.start_background_turn(
                        prompt=prompt_val,
                        model=str(job.get("model") or "auto"),
                        effort=str(job.get("effort") or "auto"),
                        relay_id=eff_relay_id,
                        timeout=max(20, min(600, int(job.get("timeout") or (240 if str(job.get("model") or "").strip().lower() == "pro" else 120)))),
                        collab_managed=True,
                        base_dir=eff_rdir,
                        purpose=eff_purpose,
                    )
                    task_id = str(task.get("task_id") or "")
                    job["task_id"] = task_id
                    _remember_collab_dispatch(eff_relay_id, eff_purpose, prompt_val, task_id, diff_hash=eff_diff_hash)
                smart_router.trigger_collab_job_thread(job)
                resp_payload: dict[str, Any] = {"ok": True, "task_id": task_id, "status": "running"}
                try:
                    wait_s = min(4.5, max(0.0, float(body.get("wait_seconds") or 0.0)))
                except (TypeError, ValueError):
                    wait_s = 0.0
                if wait_s > 0.0 and task_id:
                    done = web_relay_client.wait_for_task(task_id, wait_seconds=wait_s, base_dir=eff_rdir)
                    if isinstance(done, dict):
                        st_val = str(done.get("status") or "running")
                        ans = str(done.get("display_text") or done.get("text") or "").strip()
                        if st_val == "completed" and ans and smart_router._NEEDS_CONTEXT_REPLY_RE.search(ans):
                            resp_payload["status"] = "running"
                        else:
                            resp_payload["status"] = st_val
                            if st_val == "completed" and ans:
                                resp_payload["text"] = ans[:16000]
                                resp_payload["model_display"] = web_relay_client.normalize_mode_display(
                                    str(done.get("model_display") or done.get("model") or "")
                                )
                            eff_cdir = Path(job["collab_dir"]) if job.get("collab_dir") else cdir
                            sess_k = str(job.get("session_key") or "").strip()
                            if sess_k and (
                                st_val in ("failed", "error", "cancelled", "timed_out")
                                or (st_val == "completed" and bool(done.get("collab_done", True)))
                            ):
                                try:
                                    collab_blackboard.clear_pending_web_task(
                                        sess_k,
                                        task_id=task_id,
                                        base_dir=eff_cdir,
                                    )
                                except Exception:
                                    pass
                self._send_json(HTTPStatus.OK, resp_payload)
                return
            if path == "/api/web-relay/auto-route/clear":
                rdir = _web_relay_base_dir(config)
                web_relay_store.clear_auto_route_logs(base_dir=rdir)
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path == "/api/web-relay/logout":
                body = self._read_json_body(max_bytes=16384) or {}
                rdir = _web_relay_base_dir(config)
                raw_acct = str(body.get("account_id") or "").strip()
                try:
                    acct_id = web_relay_store.validate_account_id(raw_acct) if raw_acct else web_relay_store.get_active_account_id(base_dir=rdir)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                web_relay_store.clear_cookie(base_dir=rdir, account_id=acct_id)
                web_relay_store.update_state(
                    {
                        "logged_in": False,
                        "snlm0e": "",
                        "f_sid": "",
                        "account_email": "",
                        "available_models": [],
                        "synced_at": "",
                    },
                    base_dir=rdir,
                    account_id=acct_id,
                )
                self._send_json(HTTPStatus.OK, _collect_web_relay_status(config))
                return
            if path != "/api/shaping":
                self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")
                return
            body = self._read_json_body(max_bytes=65536)
            if body is None:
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
                "defer_component_changes",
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
            prev_cfg = load_shaping_config(m_dir)
            saved = save_shaping_config(m_dir, body)
            changed_prefix_keys = [
                k for k in _PREFIX_SENSITIVE_KEYS
                if k in body and saved.get(k) != prev_cfg.get(k)
            ]
            resp_payload: dict[str, Any] = {"ok": True, "shaping_config": saved}
            if changed_prefix_keys:
                fat_sessions = _detect_active_fat_sessions(m_dir)
                if fat_sessions:
                    max_pt = max(s["prompt_tokens"] for s in fat_sessions)
                    deferred = bool(saved.get("defer_component_changes", True))
                    resp_payload["cache_warning"] = {
                        "active_sessions": fat_sessions,
                        "max_prompt_tokens": max_pt,
                        "changed_keys": changed_prefix_keys,
                        "deferred": deferred,
                        "message": (
                            f"Active session has ~{max_pt:,} prompt tokens; prefix change ({', '.join(changed_prefix_keys)}) "
                            + (
                                "is deferred until a new session starts to protect KV cache."
                                if deferred
                                else "may trigger a cold cache miss on the next turn!"
                            )
                        ),
                    }
            self._send_json(HTTPStatus.OK, resp_payload)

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
    try:
        web_relay_store.reap_orphaned_running_tasks(
            max_age_seconds=0.0,
            base_dir=_web_relay_base_dir(config),
        )
    except Exception:
        pass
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
