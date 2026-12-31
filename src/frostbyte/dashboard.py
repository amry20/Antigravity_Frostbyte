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

from . import __version__, collab_blackboard, smart_router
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
    sync_codex_quota_from_byom,
)
_DASHBOARD_HTML_PATH = Path(__file__).resolve().parent / "static" / "dashboard.html"
CACHE_TTL_IDLE_SECONDS = 240.0
_MODEL_DASHBOARD_TTL_SECONDS: dict[str, float] = {
    "helium": 105.0,
}
_SERVER_STARTED_AT = time.time()


def _effective_dashboard_ttl_seconds(model: str) -> float:
    m = str(model or "").strip().lower()
    for key, ttl in _MODEL_DASHBOARD_TTL_SECONDS.items():
        if key in m:
            return ttl
    return CACHE_TTL_IDLE_SECONDS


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
        fdata = json.loads(resolved.read_text(encoding="utf-8-sig"))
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
    m_leaf = m.rsplit("/", 1)[-1]
    if (
        "chatgpt.com" in h
        or "openai.com" in h
        or h.startswith(("byom:chatgpt", "byom:openai", "byom:codex"))
        or "/codex/" in p
        or "/models/chatgpt/" in p
        or "/models/openai/" in p
        or m.startswith(("byom/chatgpt/", "byom/openai/", "byom/codex/"))
        or m_leaf.startswith(("gpt-", "o1", "o3", "o4", "codex"))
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


def _is_usage_unreported(ev: dict[str, Any], pt: int, out_tok: int, status_code: int) -> bool:
    """Return True for successful turns whose upstream provider reported 0/0/0 or omitted usage."""
    if status_code != 200 or pt > 0 or out_tok > 0:
        return False
    if ev.get("is_challenger") or str(ev.get("model") or "") == "frostbyte-web-relay":
        return False
    src = str(ev.get("usage_source") or "").strip().lower()
    if src in ("unavailable", "provider_zero"):
        return True
    return bool(
        ev.get("estimated_prompt_tokens")
        or ev.get("upstream_req_bytes")
        or ev.get("wire_req_bytes")
        or ev.get("req_bytes")
        or str(ev.get("transport") or "") == "byom"
    )


def _est_tokens_from_ev(ev: dict[str, Any]) -> tuple[int, int]:
    """Return best-effort (estimated_prompt_tokens, estimated_output_tokens) for display only."""
    est_pt = int(ev.get("estimated_prompt_tokens") or 0)
    if est_pt <= 0:
        req_b = int(ev.get("upstream_req_bytes") or ev.get("wire_req_bytes") or ev.get("req_bytes") or 0)
        if req_b > 0:
            est_pt = max(1, req_b // 4)
    est_out = int(ev.get("estimated_output_tokens") or 0)
    return est_pt, est_out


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
        "reported_turns": 0,
        "unreported_turns": 0,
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
        prov = _detect_provider(
            str(ev.get("host", "")),
            str(ev.get("path", "")),
            str(ev.get("model", "")),
        )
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
            "u_reported_turns": 0,
            "unreported_turns": 0,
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
            "m_reported_turns": 0,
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
        model_ttl_sec = _effective_dashboard_ttl_seconds(ev_model)
        ttl_expired = (
            raw_cache_drop
            and (
                drop_reason in ("", "upstream_eviction")
                or drop_reason.endswith("_expiry_compact")
            )
            and idle_sec is not None
            and idle_sec >= model_ttl_sec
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
        has_reported_usage = (status_code == 200) and (pt > 0 or out_tok > 0)
        usage_unreported = _is_usage_unreported(ev, pt, out_tok, status_code)
        if has_reported_usage:
            state["u_reported_turns"] += 1
            pb["reported_turns"] += 1
        if usage_unreported:
            state["unreported_turns"] += 1
            pb["unreported_turns"] += 1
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
            if has_reported_usage:
                state["m_reported_turns"] += 1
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
            # Only advance session cache baseline/timestamps on successful turns with reported prompt tokens;
            # 0/0/0 (unreported usage) or HTTP error rows must never reset cached baselines or idle clocks.
            if status_code == 200 and pt > 0:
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
                pts_q = seen_main_pts_by_sess.get(sess_id)
                if pts_q is None:
                    pts_q = deque(maxlen=16)
                    seen_main_pts_by_sess[sess_id] = pts_q
                if not pts_q or pts_q[-1] != pt:
                    pts_q.append(pt)
                if ev_ts is not None:
                    prev_main_ts_by_sess[sess_id] = ev_ts

        if idx >= recent_start:
            est_pt, est_out = _est_tokens_from_ev(ev) if usage_unreported else (0, 0)
            recent_q.append({
                **ev,
                "provider": prov,
                "uncached_tokens": uncached,
                "usage_unreported": usage_unreported,
                "est_prompt_tokens": est_pt if usage_unreported else None,
                "est_output_tokens": est_out if (usage_unreported and est_out > 0) else None,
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


def _collect_subagent_lock(mitm_dir: Path) -> dict[str, Any]:
    from .subagent_lock import summarize_subagent_lock_events

    return summarize_subagent_lock_events(mitm_dir)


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
    u_reported_turns = usage_agg["u_reported_turns"]
    unreported_turns = usage_agg["unreported_turns"]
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
    m_reported_turns = usage_agg["m_reported_turns"]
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
            "reported_turns",
            "unreported_turns",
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

    byom_cgpt_connected = False
    try:
        cgpt_mgr = _get_chatgpt_auth_mgr(Path(m_dir))
        if cgpt_mgr.load_account() is not None:
            byom_cgpt_connected = True
            cached_byom_q = cgpt_mgr.load_cached_quota()
            if cached_byom_q is not None:
                sync_codex_quota_from_byom(m_dir, cached_byom_q, force_overwrite=False)
    except Exception:
        pass
    codex_quota_state = load_codex_quota_state(m_dir)
    if not (m_dir / CODEX_QUOTA_HISTORY_FILENAME).is_file():
        record_codex_quota_history(m_dir, codex_quota_state)
    codex_quota_history = summarize_quota_history(_cached_load_quota_history(m_dir, CODEX_QUOTA_HISTORY_FILENAME), codex_quota_state)
    codex_quota_auth = load_codex_quota_auth(m_dir)
    codex_quota_refresh_available = bool(
        codex_quota_auth.get("authorization")
        or codex_quota_auth.get("cookie")
        or byom_cgpt_connected
    )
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
                "reported_turns": u_reported_turns,
                "unreported_turns": unreported_turns,
                "prompt_tokens": u_prompt,
                "cached_tokens": u_cached,
                "uncached_tokens": u_uncached,
                "candidates_tokens": u_candidates,
                "thoughts_tokens": u_thoughts,
                "output_tokens": u_output,
                "total_tokens": u_total,
                "avg_output_per_turn": (u_output // u_reported_turns) if u_reported_turns else 0,
                "avg_thoughts_per_turn": (u_thoughts // u_reported_turns) if u_reported_turns else 0,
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
                    "reported_turns": m_reported_turns,
                    "prompt_tokens": m_prompt,
                    "cached_tokens": m_cached,
                    "uncached_tokens": m_uncached,
                    "candidates_tokens": m_candidates,
                    "thoughts_tokens": m_thoughts,
                    "output_tokens": m_output,
                    "avg_output_per_turn": (m_output // m_reported_turns) if m_reported_turns else 0,
                    "thoughts_share_pct": round((m_thoughts / m_output) * 100.0, 1) if m_output > 0 else 0.0,
                    "cache_hit_pct": round((m_cached / m_prompt) * 100.0, 1) if m_prompt > 0 else 0.0,
                },
                "shaping_config": shaping_cfg,
                "recent": [dict(row) for row in reversed(annotated_usage[-40:])],
            },
        },
        "context_store": ContextStore(config.context_db_path).stats(),
        "subagent_lock": _collect_subagent_lock(m_dir),
    }


_CACHE_RESILIENCE_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("<90", 0.0, 90.0),
    ("90-120", 90.0, 120.0),
    ("120-150", 120.0, 150.0),
    ("150-180", 150.0, 180.0),
    ("180-210", 180.0, 210.0),
    ("210-240", 210.0, 240.0),
    ("240-270", 240.0, 270.0),
    ("270-300", 270.0, 300.0),
    (">300", 300.0, 1e9),
)
_CACHE_RESILIENCE_CACHE: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}


def _cache_resilience_ttl(model: str, observed: Any, overrides: dict[str, Any], native_limit: float) -> float:
    """Prefer the recorded value; estimate with current policy for old rows."""
    from math import isfinite

    def valid(value: Any) -> bool:
        return type(value) in (int, float) and value > 0 and isfinite(value)

    if valid(observed):
        return float(observed)
    name = model.casefold()
    matches = sorted((k for k in overrides if k and k.casefold() in name), key=len, reverse=True)
    ttl = next((float(overrides[k]) for k in matches if valid(overrides[k])), None)
    if name.startswith("byom/"):
        return ttl if ttl is not None else 1800.0
    model_ttl = ttl if ttl is not None else (105.0 if "helium" in name else 1800.0)
    return min(native_limit, model_ttl)


def _bucket_for_idle_sec(gap_sec: float) -> str:
    for name, lo, hi in _CACHE_RESILIENCE_BUCKETS:
        if lo <= gap_sec < hi:
            return name
    return ">300"


def _parse_usage_ts(raw_ts: Any) -> float | None:
    if isinstance(raw_ts, (int, float)):
        return float(raw_ts)
    if isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def build_cache_resilience_report(
    usage_path: Path,
    *,
    max_days: int = 14,
    compaction_ratio: float = 0.40,
) -> dict[str, Any]:
    """Compute cache drop cost by label/day and survival per model/idle bucket.

    Reads metadata fields from ``usage.jsonl`` only (never auth/header/token
    values). Per-model groupings may be confounded with calendar period or
    upstream server policy and do not imply model causation.
    """
    eff_days = max(1, min(90, int(max_days)))
    eff_r = max(0.05, min(0.95, float(compaction_ratio)))
    note = (
        "Metadata usage.jsonl saja (tanpa nilai kredensial). "
        "Perbedaan antar model dapat berimpit dengan periode waktu atau kebijakan server upstream."
    )
    empty = {
        "ok": True,
        "days": eff_days,
        "compaction_ratio": eff_r,
        "total_events": 0,
        "excluded_transitions": {"session_reset_or_native_compact": 0},
        "drops_by_day": [],
        "survival_by_model_bucket": {},
        "note": note,
    }
    if not usage_path.is_file():
        return empty
    from .state_store import read_json_dict

    ttl_cfg = read_json_dict(usage_path.parent / "model_cache_ttl.json") or {}
    native_limit = float(load_shaping_config(usage_path.parent).get("idle_compact_ttl_sec", 270))
    if native_limit <= 0:
        native_limit = 300.0
    try:
        st = usage_path.stat()
        cache_key = str(usage_path)
        sig = (st.st_mtime_ns, st.st_size, eff_days, native_limit, json.dumps(ttl_cfg, sort_keys=True))
        cached = _CACHE_RESILIENCE_CACHE.get(cache_key)
        if cached and cached[0] == sig and abs(float(cached[1].get("compaction_ratio", -1.0)) - eff_r) < 1e-9:
            return cached[1]
    except OSError:
        return empty

    from collections import defaultdict

    by_session: dict[str, list[tuple[float, int, int, str, str, bool, int, bool, bool, str, str, str, Any]]] = defaultdict(list)
    try:
        with usage_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if (
                    ev.get("status_code") != 200
                    or ev.get("is_helper")
                    or ev.get("is_checkpoint")
                    or str(ev.get("turn_kind") or "").strip().lower() == "checkpoint"
                ):
                    continue
                sid = str(ev.get("session_id") or "").strip()
                ts = _parse_usage_ts(ev.get("ts"))
                if not sid or ts is None:
                    continue
                pt = int(ev.get("prompt_tokens") or 0)
                if pt <= 0:
                    continue
                ct = int(ev.get("cached_tokens") or 0)
                model = str(ev.get("model") or "unknown").strip() or "unknown"
                reason = str(ev.get("cache_drop_reason") or "").strip()
                auth_chg = bool(ev.get("auth_changed"))
                msg_cnt = int(ev.get("messages") or 0)
                compacted = bool(ev.get("compacted"))
                compact_new_epoch = bool(ev.get("compact_new_epoch"))
                wire_root = str(ev.get("wire_root_msg_hash") or "").strip()
                sys_hash = str(ev.get("sys_hash") or "").strip()
                tools_hash = str(ev.get("tools_hash") or "").strip()
                by_session[sid].append(
                    (ts, pt, ct, model, reason, auth_chg, msg_cnt, compacted, compact_new_epoch,
                     wire_root, sys_hash, tools_hash, ev.get("cache_ttl_sec"))
                )
    except OSError:
        return empty

    day_map: dict[str, dict[str, Any]] = {}
    model_bucket: dict[str, dict[str, dict[str, float]]] = defaultdict(
        lambda: defaultdict(lambda: {"n": 0.0, "drops": 0.0, "pt_sum": 0.0, "unc_drop_sum": 0.0, "unc_hit_sum": 0.0})
    )
    total_events = 0

    excluded_resets = 0
    for items in by_session.values():
        items.sort(key=lambda x: x[0])
        for idx in range(1, len(items)):
            pts, ppt, pct, pmodel, _, _, pmsg, _, _, proot, psys, ptools, _ = items[idx - 1]
            ts, pt, ct, model, reason, auth_chg, msg_cnt, compacted, compact_new_epoch, wroot, sys_hash, tools_hash, ttl = items[idx]
            gap = ts - pts
            if gap > 21600.0 or model != pmodel:
                continue
            # A reset starts a new baseline, not a loss of the previous warm prefix.
            if compact_new_epoch or (pmsg >= 10 and 0 < msg_cnt <= 4) or reason == "compact_new_epoch":
                excluded_resets += 1
                continue
            if ppt < 50_000 or pct < 10_000:
                continue
            total_events += 1
            ref_ct = min(pct, pt) if compacted else pct
            is_drop = (ct == 0) or (ct < int(ref_ct * 0.7))
            unc = max(0, pt - ct)
            bname = _bucket_for_idle_sec(gap)
            rec = model_bucket[model][bname]
            rec["n"] += 1.0
            rec["pt_sum"] += float(pt)
            if is_drop:
                rec["drops"] += 1.0
                rec["unc_drop_sum"] += float(unc)
                day = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                d_entry = day_map.setdefault(
                    day,
                    {"day": day, "total_drops": 0, "total_uncached": 0, "auth_changed_companion": 0, "by_label": {}},
                )
                if reason:
                    label = reason
                elif psys and sys_hash and psys != sys_hash:
                    label = "system_changed"
                elif ptools and tools_hash and ptools != tools_hash:
                    label = "tools_changed"
                elif compacted:
                    label = "compacted"
                elif proot and wroot and proot != wroot and (pmsg == 0 or msg_cnt >= pmsg):
                    label = "msg[0]_changed"
                elif gap >= _cache_resilience_ttl(model, ttl, ttl_cfg, native_limit):
                    label = "ttl_idle"
                else:
                    label = "unlabeled"
                lbl_rec = d_entry["by_label"].setdefault(label, {"count": 0, "uncached_tokens": 0})
                lbl_rec["count"] += 1
                lbl_rec["uncached_tokens"] += unc
                d_entry["total_drops"] += 1
                d_entry["total_uncached"] += unc
                if auth_chg and label != "auth_changed":
                    d_entry["auth_changed_companion"] += 1
            else:
                rec["unc_hit_sum"] += float(unc)

    drops_by_day = [day_map[d] for d in sorted(day_map.keys(), reverse=True)[:eff_days]]
    survival: dict[str, list[dict[str, Any]]] = {}
    for model in sorted(model_bucket.keys()):
        rows: list[dict[str, Any]] = []
        for bname, _, _ in _CACHE_RESILIENCE_BUCKETS:
            rec = model_bucket[model].get(bname)
            if not rec or rec["n"] <= 0:
                continue
            n = int(rec["n"])
            drops = int(rec["drops"])
            hits = n - drops
            pd = drops / n
            ps = 1.0 - pd
            avg_pt = rec["pt_sum"] / n
            avg_unc_drop = (rec["unc_drop_sum"] / drops) if drops > 0 else avg_pt
            avg_unc_hit = (rec["unc_hit_sum"] / hits) if hits > 0 else 0.0
            breakeven = pd * (avg_unc_drop * eff_r) - ps * max(0.0, avg_pt * (1.0 - eff_r) - avg_unc_hit)
            rows.append(
                {
                    "bucket": bname,
                    "n": n,
                    "drops": drops,
                    "drop_rate_pct": round(pd * 100.0, 1),
                    "hit_rate_pct": round(ps * 100.0, 1),
                    "avg_prompt": int(round(avg_pt)),
                    "avg_uncached_drop": int(round(avg_unc_drop)) if drops > 0 else 0,
                    "avg_uncached_hit": int(round(avg_unc_hit)) if hits > 0 else 0,
                    "breakeven_r40_per_call": int(round(breakeven)),
                }
            )
        if rows:
            survival[model] = rows

    result = {
        "ok": True,
        "days": eff_days,
        "compaction_ratio": eff_r,
        "total_events": total_events,
        "excluded_transitions": {"session_reset_or_native_compact": excluded_resets},
        "drops_by_day": drops_by_day,
        "survival_by_model_bucket": survival,
        "note": note,
    }
    _CACHE_RESILIENCE_CACHE[cache_key] = (sig, result)
    return result


def render_dashboard_html() -> str:
    """Return the dashboard HTML page from ``static/dashboard.html``."""
    return _DASHBOARD_HTML_PATH.read_text(encoding="utf-8")


_RECENT_COLLAB_LOCK = threading.Lock()
_RECENT_COLLAB_DISPATCHES: dict[str, tuple[float, str]] = {}


def _dedup_collab_dispatch(session_key: str, purpose: str, prompt_val: str, *, diff_hash: str = "") -> str:
    """Return existing task_id if an identical collab dispatch arrived recently or was already answered."""
    key = (
        f"{session_key}|{purpose}|{diff_hash}|"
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
    session_key: str,
    purpose: str,
    prompt_val: str,
    task_id: str,
    *,
    diff_hash: str = "",
) -> None:
    if not task_id:
        return
    key = (
        f"{session_key}|{purpose}|{diff_hash}|"
        f"{hashlib.sha256(prompt_val.encode('utf-8', errors='replace')).hexdigest()[:16]}"
    )
    with _RECENT_COLLAB_LOCK:
        _RECENT_COLLAB_DISPATCHES[key] = (time.monotonic(), task_id)


def _collab_base_dir(config: Config) -> Path | None:
    if (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip():
        return None
    return (Path(config.data_dir).expanduser().resolve() / "collab").resolve()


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


def _collect_office_state(
    config: Config,
    *,
    mitm_dir: Path | None = None,
    mitm_port: int = 8082,
) -> dict[str, Any]:
    cdir = _collab_base_dir(config)
    m_dir = mitm_dir or (config.data_dir / "mitm")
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
    latest_reported_main_turn: dict[str, Any] = {}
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
        if not is_hlp and t_kind != "checkpoint":
            if not latest_main_turn:
                latest_main_turn = ev
            if not latest_reported_main_turn and int(ev.get("status_code") if ev.get("status_code") is not None else 200) == 200 and int(ev.get("prompt_tokens") or 0) > 0:
                latest_reported_main_turn = ev
        if latest_main_turn and latest_reported_main_turn and latest_helper_turn:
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
    main_status = int(latest_main_turn.get("status_code") if latest_main_turn.get("status_code") is not None else 200)
    main_usage_unreported = _is_usage_unreported(latest_main_turn, main_prompt_tok, main_out_tok, main_status)
    main_est_pt, main_est_out = _est_tokens_from_ev(latest_main_turn) if main_usage_unreported else (0, 0)
    main_tokens = main_prompt_tok + main_out_tok
    main_est_tokens = (main_est_pt + main_est_out) if main_usage_unreported else 0
    if main_prompt_tok > 0:
        main_cache_ratio: float | None = round(main_cached_tok / main_prompt_tok, 3)
    elif latest_reported_main_turn:
        rep_pt = int(latest_reported_main_turn.get("prompt_tokens") or 0)
        rep_ct = int(latest_reported_main_turn.get("cached_tokens") or 0)
        main_cache_ratio = round(rep_ct / rep_pt, 3) if rep_pt > 0 else None
    else:
        main_cache_ratio = None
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

    # 2. Helper LLM (real helper-turn telemetry from MITM usage)
    needs_ctx = str(latest_board.get("needs_context") or "").strip()
    helper_model = str(latest_helper_turn.get("model") or "")
    helper_elapsed_ms = int(latest_helper_turn.get("elapsed_ms") or 0)
    helper_ts_iso = str(latest_helper_turn.get("ts") or "")
    helper_epoch = _ts_epoch(helper_ts_iso) if helper_ts_iso else 0.0
    helper_age = max(0.0, now - helper_epoch) if helper_epoch else 9999.0
    helper_fresh = bool(helper_epoch >= boot_ts and helper_age <= 10.0)
    if helper_fresh:
        helper_state = "routing"
    elif needs_ctx and board_fresh:
        helper_state = "fetching_file"
    else:
        helper_state = "idle"

    if helper_state == "routing":
        helper_bubble = f"Helper turn ({helper_model or 'flash-lite'})"
    elif helper_state == "fetching_file":
        helper_bubble = f"Reading {needs_ctx[:60]}"
    else:
        helper_bubble = "Standby · Ready"

    # 3. Challenger / Senior Reviewer (native gemini-3-flash debate; the
    # web-relay transport is gone, so state comes from the blackboard:
    # a running collab job means it is reviewing, a fresh consensus means
    # its verdict packet has been handed to Main, otherwise it stands by).
    try:
        from .debate_providers import debate_flash_model

        challenger_model = debate_flash_model()
    except Exception:
        challenger_model = "gemini-3-flash"
    pending_job = latest_board.get("pending_collab_job") if isinstance(latest_board.get("pending_collab_job"), dict) else {}
    debate_status = str(latest_board.get("debate_status") or "").strip().lower()
    consensus = str(latest_board.get("plan_consensus") or latest_board.get("consensus") or "").strip().lower()
    reviewer_summary = str(latest_board.get("reviewer_summary") or "").strip()
    challenger_stance = ""
    _stances = latest_board.get("debate_actor_stance")
    if isinstance(_stances, dict):
        challenger_stance = str(_stances.get("challenger") or "").strip().lower()
    job_running = str(pending_job.get("status") or "").strip().lower() == "running"
    board_recent = bool(board_epoch >= boot_ts and board_age <= 240.0)
    if job_running and board_recent:
        challenger_state = "reviewing"
        challenger_loc = "review_room"
        _purpose = str(pending_job.get("purpose") or "debate").strip()
        challenger_bubble = f"Reviewing ({_purpose}) · {challenger_model}"
    elif board_recent and board_age <= 60.0 and (
        consensus in ("approved", "rejected") or debate_status in ("converged", "waiting_main")
    ):
        challenger_state = "verdict_sent"
        challenger_loc = "handover_counter"
        challenger_bubble = reviewer_summary[:120] or f"Verdict sent · {consensus or debate_status}"
    else:
        challenger_state = "standby"
        challenger_loc = "rest_room"
        challenger_bubble = "Standby · Ready"

    # 4. Spatial Zones & Active Handover Choreography
    if main_state == "reporting":
        main_loc = "boss_room"
    elif main_state in ("coding", "testing", "verified_ok", "error_check"):
        main_loc = "workshop"
    elif helper_state == "routing":
        main_loc = "handover_counter"
    else:
        main_loc = "rest_room"

    if helper_state == "fetching_file":
        helper_loc = "file_cabinet"
    elif helper_state == "routing":
        helper_loc = "handover_counter"
    else:
        helper_loc = "rest_room"

    boss_receiving = main_loc == "boss_room"
    boss_active = bool(board_fresh or helper_fresh or (main_turn_fresh and main_turn_age <= 6.0))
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

    if challenger_state == "verdict_sent" and not boss_receiving:
        active_handover = {
            "active": True,
            "from": "challenger",
            "to": "main_ide",
            "kind": "verdict",
            "label": "Challenger verdict -> main_ide",
        }
    elif helper_state == "routing":
        active_handover = {
            "active": True,
            "from": "helper",
            "to": "main_ide",
            "kind": "prompt_dispatch",
            "label": "Handover -> main_ide",
        }
    elif helper_state == "fetching_file":
        active_handover = {
            "active": True,
            "from": "helper",
            "to": "main_ide",
            "kind": "context_slice",
            "label": f"Searching Cabinet: {needs_ctx[:36]}",
        }
    elif boss_receiving:
        active_handover = {
            "active": True,
            "from": "main_ide",
            "to": "boss",
            "kind": "report_presentation",
            "label": "Presenting Result -> Boss",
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
        helper_epoch if helper_epoch >= boot_ts else 0.0,
        board_epoch if (board_epoch >= boot_ts and needs_ctx) else 0.0,
    )

    main_idle_s, main_rest_act = _idle_meta(main_last_ep, 0.0) if main_loc == "rest_room" else (0.0, "active")
    helper_idle_s, helper_rest_act = _idle_meta(helper_last_ep, 20.0) if helper_loc == "rest_room" else (0.0, "active")
    challenger_last_ep = board_epoch if board_epoch >= boot_ts else 0.0
    challenger_idle_s, challenger_rest_act = (
        _idle_meta(challenger_last_ep, 40.0) if challenger_loc == "rest_room" else (0.0, "active")
    )

    _rest_labels = {
        "desk_check": "Standby · Desk Check",
        "pantry_coffee": "Standby · Getting Coffee",
        "whiteboard_glance": "Standby · Checking Notes",
    }
    if main_loc == "rest_room" and main_rest_act in _rest_labels:
        main_bubble = _rest_labels[main_rest_act]
    if helper_loc == "rest_room" and helper_rest_act in _rest_labels:
        helper_bubble = _rest_labels[helper_rest_act]
    if challenger_loc == "rest_room" and challenger_rest_act in _rest_labels:
        challenger_bubble = _rest_labels[challenger_rest_act]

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
                "updated_at": board_ts_iso or helper_ts_iso,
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
                "est_tokens_total": main_est_tokens,
                "usage_unreported": main_usage_unreported,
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
                "elapsed_ms": helper_elapsed_ms,
                "target": "main_ide",
                "context_file": needs_ctx[:120],
                "updated_at": helper_ts_iso,
            },
            "challenger": {
                "state": challenger_state,
                "location": challenger_loc,
                "rest_activity": challenger_rest_act,
                "idle_seconds": challenger_idle_s,
                "bubble": challenger_bubble,
                "model": challenger_model,
                "consensus": consensus,
                "debate_status": debate_status,
                "stance": challenger_stance,
                "target": "main_ide",
                "updated_at": board_ts_iso,
            },
        },
        "telemetry": {
            "proxy_port": int(mitm_port),
            "proxy_online": proxy_online,
            "requests_recent": len(usage_tail),
            "boards_count": len(boards),
            "tokens_last": main_tokens,
            "cache_ratio": main_cache_ratio,
        },
        "active_handover": active_handover,
        "active_links": [
            {"from": "helper", "to": "main_ide", "kind": "route", "active": helper_fresh},
            {
                "from": "challenger",
                "to": "main_ide",
                "kind": "verdict",
                "active": challenger_state in ("reviewing", "verdict_sent"),
            },
        ],
    }


_CHATGPT_AUTH_MGRS: dict[str, Any] = {}
_CHATGPT_AUTH_LOCK = threading.Lock()


def _get_chatgpt_auth_mgr(mitm_dir: Path):
    from .byom.chatgpt_auth import ChatGPTAuthManager

    key = str(Path(mitm_dir).resolve())
    with _CHATGPT_AUTH_LOCK:
        mgr = _CHATGPT_AUTH_MGRS.get(key)
        if mgr is None:
            mgr = ChatGPTAuthManager(mitm_dir=Path(mitm_dir))
            _CHATGPT_AUTH_MGRS[key] = mgr
        return mgr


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
            if path == "/api/cache-resilience":
                days = 14
                if "?" in self.path:
                    from urllib.parse import parse_qs

                    qs = parse_qs(self.path.split("?", 1)[1])
                    raw_days = (qs.get("days") or [""])[0].strip()
                    if raw_days:
                        try:
                            days = int(raw_days)
                        except ValueError:
                            days = 14
                rep = build_cache_resilience_report(m_dir / "usage.jsonl", max_days=days)
                self._send_json(HTTPStatus.OK, rep)
                return
            if path == "/api/prompt-improve/log":
                from urllib.parse import parse_qs
                from .prompt_improve import load_prompt_improve_log

                limit = 30
                if "?" in self.path:
                    qs = parse_qs(self.path.split("?", 1)[1])
                    raw_lim = (qs.get("limit") or [""])[0].strip()
                    if raw_lim:
                        try:
                            limit = int(raw_lim)
                        except ValueError:
                            limit = 30
                items = load_prompt_improve_log(Path(m_dir) / "prompt_improve_log.jsonl", limit=limit)
                shaping_cfg = load_shaping_config(m_dir)
                avail_models: list[dict[str, str]] = [
                    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite (CloudCode)"}
                ]
                try:
                    from .byom.config import load_byom_config

                    bcfg = load_byom_config(Path(m_dir))
                    if bcfg.enabled:
                        for prov in bcfg.providers:
                            if not prov.enabled:
                                continue
                            for bm in prov.models:
                                if bm.enabled:
                                    ref = f"byom/{prov.id}/{bm.id}"
                                    avail_models.append({
                                        "id": ref,
                                        "label": f"BYOM · {prov.id} / {bm.name or bm.id}",
                                    })
                except Exception:
                    pass
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "items": items,
                        "prompt_improve_mode": str(shaping_cfg.get("prompt_improve_mode") or "prefix"),
                        "prompt_improve_model": str(shaping_cfg.get("prompt_improve_model") or "gemini-3.5-flash-lite"),
                        "available_scout_models": avail_models,
                    },
                )
                return
            if path == "/api/headshot/log":
                from urllib.parse import parse_qs
                from .headshot import load_headshot_log

                limit = 100
                status_filter = "all"
                query = ""
                if "?" in self.path:
                    qs = parse_qs(self.path.split("?", 1)[1])
                    raw_lim = (qs.get("limit") or [""])[0].strip()
                    if raw_lim:
                        try:
                            limit = int(raw_lim)
                        except ValueError:
                            limit = 100
                    status_filter = (qs.get("filter") or ["all"])[0].strip() or "all"
                    query = (qs.get("q") or [""])[0].strip()
                payload = load_headshot_log(
                    data_dir=config.data_dir,
                    collab_dir=Path(config.data_dir).expanduser().resolve() / "collab",
                    limit=limit,
                    status_filter=status_filter,
                    query=query,
                )
                self._send_json(HTTPStatus.OK, payload)
                return
            if path == "/api/headshot/config":
                from .headshot import resolve_headshot_model_config

                cfg_hs = resolve_headshot_model_config(
                    data_dir=config.data_dir,
                    mitm_dir=m_dir,
                )
                self._send_json(HTTPStatus.OK, {"ok": True, **cfg_hs})
                return
            if path == "/api/prompt-polish/log":
                from urllib.parse import parse_qs
                from .prompt_improve import load_prompt_polish_log

                limit = 50
                status_filter = "all"
                query = ""
                if "?" in self.path:
                    qs = parse_qs(self.path.split("?", 1)[1])
                    raw_lim = (qs.get("limit") or [""])[0].strip()
                    if raw_lim:
                        try:
                            limit = int(raw_lim)
                        except ValueError:
                            limit = 50
                    status_filter = (qs.get("filter") or ["all"])[0].strip() or "all"
                    query = (qs.get("q") or [""])[0].strip()
                payload = load_prompt_polish_log(
                    Path(m_dir) / "prompt_improve_log.jsonl",
                    limit=limit,
                    status_filter=status_filter,
                    query=query,
                )
                shaping_cfg = load_shaping_config(m_dir)
                env_raw = os.environ.get("FROSTBYTE_PROMPT_IMPROVE", "").strip().lower()
                env_off = env_raw in {"off", "0", "false", "no"}
                eff_mode = "off" if env_off else str(shaping_cfg.get("prompt_improve_mode") or "prefix")
                payload["config"] = {
                    "mode": eff_mode,
                    "model": str(shaping_cfg.get("prompt_improve_model") or "gemini-3.5-flash-lite"),
                    "env_kill_switch": env_off,
                }
                self._send_json(HTTPStatus.OK, payload)
                return
            if path == "/api/epoch-memory":
                from urllib.parse import parse_qs
                from .context_store import ContextStore

                store = ContextStore(config.context_db_path)
                sid = ""
                limit = 50
                if "?" in self.path:
                    qs = parse_qs(self.path.split("?", 1)[1])
                    sid = (qs.get("sid") or [""])[0].strip()
                    raw_lim = (qs.get("limit") or [""])[0].strip()
                    if raw_lim:
                        try:
                            limit = int(raw_lim)
                        except ValueError:
                            limit = 50
                sf_stats = store.get_slot_fill_stats()
                if sid:
                    rec = store.load_epoch_memory(sid)
                    if rec is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "session_not_found", "slot_fill_stats": sf_stats})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, **rec, "slot_fill_stats": sf_stats})
                    return
                sessions = store.list_epoch_memories(limit=limit)
                self._send_json(HTTPStatus.OK, {"ok": True, "sessions": sessions, "slot_fill_stats": sf_stats})
                return
            if path.startswith("/api/byom/"):
                from .byom.browser_guard import browser_request_allowed

                allowed_req, guard_reason = browser_request_allowed(self.headers)
                if not allowed_req:
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": guard_reason})
                    return
            if path == "/api/byom/state":
                import urllib.request as _urlreq
                from .byom.chatgpt_auth import ChatGPTAuthManager
                from .byom.config import PROVIDER_PRESETS, load_byom_config
                from .byom.ide_sync import get_sync_status

                cfg_byom = load_byom_config(m_dir)
                gw_running = _is_port_open(cfg_byom.host, cfg_byom.port, timeout=0.2)
                cgpt = _get_chatgpt_auth_mgr(Path(m_dir))

                usage_p = Path(m_dir) / "usage.jsonl"
                byom_rows: list[dict[str, Any]] = []
                if usage_p.is_file():
                    for _line in usage_p.read_text(encoding="utf-8", errors="replace").splitlines():
                        if not _line.strip():
                            continue
                        try:
                            _rec = json.loads(_line)
                        except Exception:
                            continue
                        if isinstance(_rec, dict) and _rec.get("transport") == "byom":
                            byom_rows.append(_rec)
                byom_rows = byom_rows[-200:]
                tiers_cnt: dict[str, int] = {}
                for _r in byom_rows:
                    _t = str(_r.get("service_tier") or "").strip()
                    if _t:
                        tiers_cnt[_t] = tiers_cnt.get(_t, 0) + 1
                telemetry_summary = {
                    "records": len(byom_rows),
                    "errors": sum(1 for _r in byom_rows if int(_r.get("status_code") or 0) >= 400),
                    "fallback_requests": sum(1 for _r in byom_rows if len(_r.get("fallback_chain") or []) > 1),
                    "estimated_cost_usd": round(sum(float(_r.get("estimated_cost_usd") or 0.0) for _r in byom_rows), 6),
                    "reference_cost_usd": round(sum(float(_r.get("reference_cost_usd") or 0.0) for _r in byom_rows), 6),
                    "service_tiers": tiers_cnt,
                }
                catalog_fetches: dict[str, Any] = {"count": 0, "fetches": []}
                if gw_running:
                    try:
                        _opener = _urlreq.build_opener(_urlreq.ProxyHandler({}))
                        with _opener.open(
                            f"http://{cfg_byom.host}:{cfg_byom.port}/api/v1/catalog/fetches",
                            timeout=0.25,
                        ) as _resp:
                            _cf = json.loads(_resp.read().decode("utf-8", errors="replace"))
                            if isinstance(_cf, dict):
                                catalog_fetches = {
                                    "count": int(_cf.get("count") or 0),
                                    "fetches": list(_cf.get("fetches") or [])[-10:],
                                }
                    except Exception:
                        pass

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "config": cfg_byom.to_dict(mask_secrets=True),
                        "presets": PROVIDER_PRESETS,
                        "gateway_running": gw_running,
                        "gateway_url": f"http://{cfg_byom.host}:{cfg_byom.port}",
                        "sync_status": get_sync_status(cfg_byom, mitm_dir=Path(m_dir)),
                        "chatgpt_auth": cgpt.status(),
                        "telemetry": telemetry_summary,
                        "catalog_fetches": catalog_fetches,
                    },
                )
                return
            if path == "/api/byom/chatgpt/status":
                cgpt = _get_chatgpt_auth_mgr(Path(m_dir))
                self._send_json(HTTPStatus.OK, {"ok": True, **cgpt.status()})
                return
            if path == "/api/byom/chatgpt/quota":
                from urllib.parse import parse_qs

                cgpt = _get_chatgpt_auth_mgr(Path(m_dir))
                force = False
                if "?" in self.path:
                    qs = parse_qs(self.path.split("?", 1)[1])
                    raw_f = (qs.get("force") or [""])[0].strip().lower()
                    force = raw_f in {"1", "true", "yes"}
                if cgpt.load_account() is None:
                    self._send_json(HTTPStatus.OK, {"ok": True, "connected": False, "quota": None})
                    return
                try:
                    quota = cgpt.fetch_quota(force=force, max_age_sec=30.0)
                    self._send_json(HTTPStatus.OK, {"ok": True, "connected": True, "quota": quota})
                except Exception as exc_q:
                    cached = cgpt.load_cached_quota()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": cached is not None,
                            "connected": True,
                            "quota": cached,
                            "error": str(exc_q),
                        },
                    )
                return
            if path == "/api/byom/detect-local":
                from .byom.gateway import detect_local_runtimes

                found = detect_local_runtimes()
                self._send_json(HTTPStatus.OK, {"ok": True, "runtimes": found})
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
            if path.startswith("/api/byom/"):
                from .byom.browser_guard import browser_request_allowed

                allowed_req, guard_reason = browser_request_allowed(self.headers)
                if not allowed_req:
                    try:
                        clen = int(self.headers.get("Content-Length") or "0")
                        if 0 < clen <= 65536 and getattr(self, "rfile", None) is not None:
                            self.rfile.read(clen)
                    except Exception:
                        pass
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": guard_reason})
                    return
                body = self._read_json_body(max_bytes=131072)
                if body is None:
                    return
                from .byom.config import (
                    MASKED_SECRET,
                    BYOMModelConfig,
                    BYOMProviderConfig,
                    BYOMRoutingConfig,
                    load_byom_config,
                    save_byom_config,
                    provider_url_origin,
                    validate_provider_base_url,
                    validate_proxy_url,
                )
                from .byom.gateway import fetch_provider_models, probe_model
                from .byom.ide_sync import apply_sync, remove_sync

                cfg_byom = load_byom_config(m_dir)
                try:
                    if path == "/api/byom/fetch-models":
                        base_url = validate_provider_base_url(str(body.get("base_url") or "").strip())
                        dialect = str(body.get("dialect") or "openai-compatible").strip().lower()
                        api_key = str(body.get("api_key") or "").strip()
                        api_key_env = str(body.get("api_key_env") or "").strip()
                        pid = str(body.get("provider_id") or "").strip()
                        is_masked_or_empty = (not api_key) or (api_key == MASKED_SECRET) or (set(api_key) == {"•"})
                        existing = next(
                            (p for p in cfg_byom.providers if pid and p.id.lower() == pid.lower()),
                            None,
                        )
                        if existing is not None and provider_url_origin(existing.base_url) != provider_url_origin(base_url):
                            if (api_key and is_masked_or_empty) or (
                                not api_key_env and is_masked_or_empty and (existing.api_key or existing.api_key_env)
                            ) or (api_key_env and api_key_env == existing.api_key_env):
                                raise ValueError("Provider destination changed; re-enter credentials for the new origin")
                            existing = None
                        if is_masked_or_empty:
                            api_key = ""
                            if not api_key_env and existing is not None:
                                api_key = existing.resolved_api_key()
                        res = fetch_provider_models(
                            base_url=base_url,
                            dialect=dialect,
                            api_key=api_key,
                            api_key_env=api_key_env,
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/byom/provider":
                        raw_p = body.get("provider") if isinstance(body.get("provider"), dict) else body
                        pid = str(raw_p.get("id") or "").strip()
                        if not pid:
                            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "provider id is required"})
                            return
                        existing = next((p for p in cfg_byom.providers if p.id.lower() == pid.lower()), None)
                        new_p = BYOMProviderConfig.from_dict(raw_p)
                        if existing is not None:
                            same_origin = provider_url_origin(existing.base_url) == provider_url_origin(new_p.base_url)
                            masked_key = new_p.api_key == MASKED_SECRET or set(new_p.api_key) == {"•"}
                            masked_headers = any(v == MASKED_SECRET or set(v) == {"•"} for v in new_p.custom_headers.values())
                            if not same_origin and (
                                masked_key or masked_headers
                                or (existing.api_key and not new_p.api_key)
                                or (existing.api_key_env and new_p.api_key_env == existing.api_key_env)
                            ):
                                raise ValueError("Provider destination changed; clear or re-enter credentials for the new origin")
                            if same_origin and (not new_p.api_key or masked_key):
                                new_p.api_key = existing.api_key
                            for hk, hv in list(new_p.custom_headers.items()):
                                if hv == MASKED_SECRET or set(hv) == {"•"}:
                                    if not same_origin or hk not in existing.custom_headers:
                                        raise ValueError("Masked header has no matching credential at this origin")
                                    new_p.custom_headers[hk] = existing.custom_headers[hk]
                            # Preserve per-model customizations (context_window, max_tokens, etc.)
                            # when the UI re-saves a provider without resending those fields.
                            old_by_id = {m.id: m for m in existing.models}
                            raw_models_by_id = {
                                str(rm.get("id") or "").strip(): rm
                                for rm in (raw_p.get("models") or [])
                                if isinstance(rm, dict)
                            }
                            for nm in new_p.models:
                                old_m = old_by_id.get(nm.id)
                                raw_m = raw_models_by_id.get(nm.id) or {}
                                if old_m is not None:
                                    if "context_window" not in raw_m:
                                        nm.context_window = old_m.context_window
                                    if "max_tokens" not in raw_m:
                                        nm.max_tokens = old_m.max_tokens
                                    if "hidden" not in raw_m:
                                        nm.hidden = old_m.hidden
                                    if "fast" not in raw_m:
                                        nm.fast = old_m.fast
                                    for pkey in ("input_per_m", "output_per_m", "cache_read_per_m", "cache_create_per_m"):
                                        if pkey not in raw_m:
                                            setattr(nm, pkey, getattr(old_m, pkey))
                            cfg_byom.providers = [new_p if p.id.lower() == pid.lower() else p for p in cfg_byom.providers]
                        else:
                            cfg_byom.providers.append(new_p)
                        save_byom_config(cfg_byom, m_dir)
                        self._send_json(HTTPStatus.OK, {"ok": True, "config": cfg_byom.to_dict(mask_secrets=True)})
                        return
                    if path == "/api/byom/provider/delete":
                        pid = str(body.get("id") or "").strip()
                        cfg_byom.providers = [p for p in cfg_byom.providers if p.id != pid]
                        save_byom_config(cfg_byom, m_dir)
                        self._send_json(HTTPStatus.OK, {"ok": True, "config": cfg_byom.to_dict(mask_secrets=True)})
                        return
                    if path == "/api/byom/model/toggle":
                        pid = str(body.get("provider_id") or "").strip()
                        mid = str(body.get("model_id") or "").strip()
                        for p in cfg_byom.providers:
                            if p.id == pid:
                                for m in p.models:
                                    if m.id == mid:
                                        if "enabled" in body:
                                            m.enabled = bool(body["enabled"])
                                        if "hidden" in body:
                                            m.hidden = bool(body["hidden"])
                                        if "reasoning" in body:
                                            m.reasoning = bool(body["reasoning"])
                                        if "fast" in body:
                                            m.fast = bool(body["fast"])
                                        if "context_window" in body:
                                            raw_cw = body["context_window"]
                                            if isinstance(raw_cw, bool):
                                                raise ValueError("context_window must be an integer")
                                            val_cw = int(raw_cw)
                                            if val_cw < 1024 or val_cw > 10_000_000:
                                                raise ValueError("context_window must be between 1024 and 10000000")
                                            m.context_window = val_cw
                                        if "max_tokens" in body:
                                            raw_mt = body["max_tokens"]
                                            if isinstance(raw_mt, bool):
                                                raise ValueError("max_tokens must be an integer")
                                            val_mt = int(raw_mt)
                                            if val_mt < 256 or val_mt > 1_000_000:
                                                raise ValueError("max_tokens must be between 256 and 1000000")
                                            m.max_tokens = val_mt
                                        for pkey in ("input_per_m", "output_per_m", "cache_read_per_m", "cache_create_per_m"):
                                            if pkey in body:
                                                raw_p = body[pkey]
                                                if raw_p in (None, ""):
                                                    setattr(m, pkey, None)
                                                else:
                                                    val_p = float(raw_p)
                                                    if val_p < 0:
                                                        raise ValueError(f"{pkey} must be >= 0")
                                                    setattr(m, pkey, val_p)
                        save_byom_config(cfg_byom, m_dir)
                        self._send_json(HTTPStatus.OK, {"ok": True, "config": cfg_byom.to_dict(mask_secrets=True)})
                        return
                    if path == "/api/byom/settings":
                        if "enabled" in body:
                            cfg_byom.enabled = bool(body["enabled"])
                        if "unlock_orchestrator" in body:
                            cfg_byom.unlock_orchestrator = bool(body["unlock_orchestrator"])
                        if "port" in body and isinstance(body["port"], int) and 1024 <= body["port"] <= 65535:
                            cfg_byom.port = int(body["port"])
                        if "proxy_url" in body:
                            raw_proxy = str(body.get("proxy_url") or "").strip()
                            cfg_byom.proxy_url = validate_proxy_url(raw_proxy) if raw_proxy else ""
                        if isinstance(body.get("routing"), dict):
                            merged_r = {**cfg_byom.routing.to_dict(), **body["routing"]}
                            cfg_byom.routing = BYOMRoutingConfig.from_dict(merged_r)
                        save_byom_config(cfg_byom, m_dir)
                        self._send_json(HTTPStatus.OK, {"ok": True, "config": cfg_byom.to_dict(mask_secrets=True)})
                        return
                    if path == "/api/byom/probe":
                        pid = str(body.get("provider_id") or "").strip()
                        mid = str(body.get("model_id") or "").strip()
                        prov = next((p for p in cfg_byom.providers if p.id == pid), None)
                        if prov is None:
                            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "provider_not_found"})
                            return
                        mod = next((m for m in prov.models if m.id == mid), None) or BYOMModelConfig(id=mid)
                        res = probe_model(prov, mod, mitm_dir=Path(m_dir))
                        self._send_json(HTTPStatus.OK, {"ok": True, "probe": res})
                        return
                    if path == "/api/byom/chatgpt/login":
                        cgpt = _get_chatgpt_auth_mgr(Path(m_dir))
                        open_browser = bool(body.get("open_browser", True))
                        res = cgpt.start_browser_login(open_browser=open_browser)
                        self._send_json(HTTPStatus.OK, {**res, "chatgpt_auth": cgpt.status()})
                        return
                    if path == "/api/byom/chatgpt/import-codex":
                        from .byom.chatgpt_auth import sync_chatgpt_provider_models

                        cgpt = _get_chatgpt_auth_mgr(Path(m_dir))
                        acc = cgpt.import_codex_auth_file()
                        models_list: list[dict[str, Any]] = []
                        fetch_err = ""
                        try:
                            models_list = cgpt.fetch_models()
                            if models_list:
                                sync_chatgpt_provider_models(Path(m_dir), models_list)
                        except Exception as exc_fetch:
                            fetch_err = str(exc_fetch)
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": True,
                                "account": acc.summary(),
                                "models_count": len(models_list),
                                "fetch_error": fetch_err,
                                "chatgpt_auth": cgpt.status(),
                            },
                        )
                        return
                    if path == "/api/byom/chatgpt/fetch-models":
                        from .byom.chatgpt_auth import sync_chatgpt_provider_models

                        cgpt = _get_chatgpt_auth_mgr(Path(m_dir))
                        models_list = cgpt.fetch_models()
                        sync_chatgpt_provider_models(Path(m_dir), models_list)
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": True,
                                "models": [m["id"] for m in models_list],
                                "count": len(models_list),
                                "chatgpt_auth": cgpt.status(),
                            },
                        )
                        return
                    if path == "/api/byom/chatgpt/logout":
                        cgpt = _get_chatgpt_auth_mgr(Path(m_dir))
                        acc_id = str((body or {}).get("account_id") or "").strip() if isinstance(body, dict) else ""
                        cgpt.logout(account_id=acc_id)
                        self._send_json(HTTPStatus.OK, {"ok": True, "chatgpt_auth": cgpt.status()})
                        return
                    if path == "/api/byom/chatgpt/pool":
                        cgpt = _get_chatgpt_auth_mgr(Path(m_dir))
                        b = body if isinstance(body, dict) else {}
                        action = str(b.get("action") or "").strip().lower()
                        if action == "set_mode":
                            cgpt.set_pool_mode(str(b.get("pool_mode") or "priority"))
                        elif action == "set_enabled":
                            if not cgpt.set_account_enabled(str(b.get("account_id") or ""), bool(b.get("enabled", True))):
                                raise ValueError("Account not found")
                        elif action == "reorder":
                            ids = b.get("account_ids")
                            if not isinstance(ids, list):
                                raise ValueError("account_ids must be a list")
                            cgpt.reorder_accounts([str(x) for x in ids])
                        elif action == "reset_cooldown":
                            cgpt.reset_account_cooldown(str(b.get("account_id") or ""))
                        elif action == "remove":
                            if not cgpt.remove_account(str(b.get("account_id") or "")):
                                raise ValueError("Account not found")
                        else:
                            raise ValueError(f"Unsupported pool action: {action!r}")
                        self._send_json(HTTPStatus.OK, {"ok": True, "chatgpt_auth": cgpt.status()})
                        return
                    if path == "/api/byom/sync":
                        res = apply_sync(
                            cfg_byom,
                            mitm_dir=Path(m_dir),
                            sync_vscode_extension=bool(body.get("sync_vscode_extension", False)),
                            omit_gemini_api_key=bool(body.get("omit_gemini_api_key", False)),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/byom/unsync":
                        res = remove_sync(cfg_byom, mitm_dir=Path(m_dir))
                        self._send_json(HTTPStatus.OK, res)
                        return
                except (ValueError, FileNotFoundError, RuntimeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown BYOM endpoint: {path}"})
                return
            if path == "/api/headshot/config":
                from .byom.browser_guard import browser_request_allowed
                from .headshot import save_headshot_model_config

                allowed_req, guard_reason = browser_request_allowed(self.headers)
                if not allowed_req:
                    try:
                        clen = int(self.headers.get("Content-Length") or "0")
                        if 0 < clen <= 65536 and getattr(self, "rfile", None) is not None:
                            self.rfile.read(clen)
                    except Exception:
                        pass
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": guard_reason})
                    return
                body = self._read_json_body(max_bytes=16384)
                if body is None:
                    return
                raw_ref = str(body.get("ref") or body.get("model_ref") or body.get("model") or "").strip()
                raw_prov = str(body.get("provider") or "").strip()
                raw_thinking = body.get("thinking_level") if "thinking_level" in body else None
                if not raw_ref and not raw_prov and raw_thinking is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "model ref or thinking_level is required"})
                    return
                try:
                    updated = save_headshot_model_config(
                        raw_ref,
                        provider=raw_prov,
                        thinking_level=str(raw_thinking) if raw_thinking is not None else None,
                        data_dir=config.data_dir,
                        mitm_dir=m_dir,
                        validate_catalog=True,
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, **updated})
                return
            if path == "/api/epoch-memory/idea-status":
                from .context_store import ContextStore

                body = self._read_json_body(max_bytes=16384)
                if body is None:
                    return
                sid = str(body.get("session_key") or "").strip()
                idea_ref = str(body.get("idea_ref") or "").strip()
                status = str(body.get("status") or "").strip().lower()
                reason = str(body.get("reason") or "").strip()[:200]
                if not sid or not idea_ref or status not in {"open", "done", "discarded"}:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "session_key, idea_ref, and status (open|done|discarded) are required"},
                    )
                    return
                store = ContextStore(config.context_db_path)
                updated = store.update_epoch_idea_status(sid, idea_ref, status, reason=reason)
                if updated is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "session_or_idea_not_found"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, **updated})
                return
            if path == "/api/prompt-improve":
                from .prompt_improve import append_prompt_improve_log, improve_prompt, summarize_rejection_meta

                body = self._read_json_body(max_bytes=32768)
                if body is None:
                    return
                raw_prompt = str(body.get("prompt") or "")
                cwd_val = str(body.get("cwd") or "").strip() or None
                sid_val = str(body.get("sid") or "").strip()
                use_helper = bool(body.get("use_helper", False))
                shaping_cfg = load_shaping_config(m_dir)
                req_model = str(body.get("model") or shaping_cfg.get("prompt_improve_model") or "gemini-3.5-flash-lite").strip()
                slot_filler = None
                if use_helper and req_model.lower().startswith("byom/"):
                    from .prompt_improve import call_prompt_slot_fill_helper

                    def _composer_byom_scout(_p: str) -> dict[str, Any]:
                        return call_prompt_slot_fill_helper(
                            _p,
                            model=req_model,
                            mitm_dir=Path(m_dir),
                            timeout_sec=25.0,
                        )

                    slot_filler = _composer_byom_scout
                res = improve_prompt(
                    raw_prompt,
                    cwd=cwd_val,
                    context_db_path=config.context_db_path,
                    sid=sid_val,
                    slot_filler=slot_filler,
                    use_helper=bool(use_helper and slot_filler is not None),
                    allow_helper_veto=False,
                )
                rej_meta = summarize_rejection_meta(res.rejected_items)
                if res.action != "flagged_secret" and res.status in {"improved", "fallback"}:
                    m = res.metrics or {}
                    br = res.briefing if isinstance(res.briefing, dict) else {}
                    append_prompt_improve_log(
                        Path(m_dir) / "prompt_improve_log.jsonl",
                        {
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "mode": "composer",
                            "status": res.status,
                            "action": res.action,
                            "evidence_mode": res.evidence_mode,
                            "model": req_model if res.helper_used else "fast-path-ast",
                            "helper_used": bool(res.helper_used),
                            "prompt_tokens": int(m.get("prompt_tokens") or 0),
                            "output_tokens": int(m.get("output_tokens") or 0),
                            "latency_ms": int(m.get("latency_ms") or 0),
                            "accepted": int(m.get("accepted") or 0),
                            "rejected": int(m.get("rejected") or 0),
                            "rejected_meta": rej_meta,
                            "err_info": [str(m["helper_error"])] if m.get("helper_error") else [],
                            "briefing_source": str(br.get("source") or m.get("briefing_source") or "none"),
                            "briefing_targets": len(br.get("targets") or []),
                            "briefing_tests": len(br.get("tests") or []),
                            "briefing_ms": int(br.get("latency_ms") or m.get("briefing_ms") or 0),
                            "scout_used": list(br.get("scout_terms_used") or []),
                            "scout_dropped": list(br.get("scout_terms_dropped") or []),
                            "briefing": {
                                "source": str(br.get("source") or "none"),
                                "targets": list(br.get("targets") or [])[:4],
                                "tests": list(br.get("tests") or [])[:3],
                                "verify_cmd": str(br.get("verify_cmd") or ""),
                                "invariants": list(br.get("invariants") or [])[:2],
                                "scout_terms_used": list(br.get("scout_terms_used") or []),
                                "scout_terms_dropped": list(br.get("scout_terms_dropped") or []),
                            },
                            "original": res.original,
                            "improved": res.improved,
                            "typo_warnings": list(res.typo_warnings or []),
                            "stale_warnings": list(res.stale_warnings or []),
                        },
                    )
                self._send_json(HTTPStatus.OK, {"ok": True, **res.to_dict(), "rejected_meta": rej_meta})
                return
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
            if path == "/api/collab/dispatch":
                body = self._read_json_body(max_bytes=65536)
                if body is None:
                    return
                prompt_val = str(body.get("prompt") or "").strip()
                if not prompt_val:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "prompt is required"})
                    return
                cdir = _collab_base_dir(config)
                job = dict(body)
                # Native debate (gemini-3-flash) / opt-in bridge-API only:
                # never pre-create a provider task here; the collab job
                # schedules its own turn. Drop legacy provider-routing keys
                # a stale caller may still send.
                for legacy_key in ("task_id", "wait_seconds"):
                    job.pop(legacy_key, None)
                if not job.get("collab_dir") and cdir is not None:
                    job["collab_dir"] = str(cdir)
                if not job.get("mitm_dir"):
                    job["mitm_dir"] = str((Path(config.data_dir).expanduser().resolve() / "mitm"))
                session_key = str(job.get("session_key") or "default")
                job["session_key"] = session_key
                eff_purpose = str(job.get("purpose") or "qa")
                job["purpose"] = eff_purpose
                if eff_purpose in ("mid_task_check", "post_fix_review"):
                    try:
                        sess_k = collab_blackboard.validate_session_key(session_key)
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
                dup_tid = _dedup_collab_dispatch(session_key, eff_purpose, prompt_val, diff_hash=eff_diff_hash)
                if dup_tid:
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "task_id": dup_tid, "status": "running", "deduplicated": True},
                    )
                    return
                smart_router.trigger_collab_job_thread(job)
                _remember_collab_dispatch(session_key, eff_purpose, prompt_val, "prespin_pending", diff_hash=eff_diff_hash)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "task_id": "prespin_pending", "status": "running", "debate_managed": True},
                )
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
            if "prompt_improve_mode" in body:
                pim = body["prompt_improve_mode"]
                if not isinstance(pim, str) or pim.strip().lower() not in {"off", "prefix", "auto"}:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "prompt_improve_mode must be 'off', 'prefix', or 'auto'"},
                    )
                    return
            if "prompt_improve_model" in body:
                pm = body["prompt_improve_model"]
                if not isinstance(pm, str) or not pm.strip() or len(pm.strip()) > 120:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "prompt_improve_model must be a non-empty string (<= 120 chars)"},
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
