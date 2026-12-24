"""Read-only prompt-shaping and tail-condensing state report for FrostByte."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import time
from typing import Any

from .state_store import resolve_mitm_dir

DEFAULT_LIMIT = 20

SESSION_CACHE_TRACKS_FILE = "session_cache_tracks.json"
TAIL_FROZEN_FILE = "tail_frozen.json"
FROZEN_PREFIXES_FILE = "frozen_prefixes.json"
COMPACT_EPOCHS_FILE = "compact_epochs.json"
USAGE_FILE = "usage.jsonl"
SHAPING_CONFIG_FILE = "shaping_config.json"

_EVICTION_REASONS = {"upstream_eviction", "upstream_replica_drift"}


def resolve_mitm_dir_readonly(
    mitm_dir: Path | str | None = None,
    *,
    data_dir: Path | str | None = None,
) -> Path:
    """Resolve the MITM persistence directory without creating directories or files."""
    if mitm_dir is not None:
        return Path(mitm_dir).expanduser()
    if data_dir is not None:
        return Path(data_dir).expanduser() / "mitm"
    env_mitm = (os.environ.get("FROSTBYTE_MITM_DIR") or "").strip()
    if env_mitm:
        return Path(env_mitm).expanduser()
    return resolve_mitm_dir()


def _utc_iso(ts: float | None) -> str | None:
    if ts is None or not math.isfinite(ts) or ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return None


def _format_age(seconds: float | None) -> str:
    if seconds is None or not math.isfinite(seconds):
        return "-"
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    if sec < 86400:
        hours = sec // 3600
        mins = (sec % 3600) // 60
        return f"{hours}h{mins:02d}m"
    days = sec // 86400
    hours = (sec % 86400) // 3600
    return f"{days}d{hours:02d}h"


def _reject_non_finite(constant: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {constant}")


def _safe_nonneg_int(raw: Any) -> tuple[int | None, bool]:
    """Parse a non-negative integer; returns (value, is_valid_or_absent)."""
    if raw is None:
        return None, True
    if isinstance(raw, bool):
        return None, False
    if isinstance(raw, int):
        return (raw, True) if raw >= 0 else (None, False)
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw < 0:
            return None, False
        return int(raw), True
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, True
        try:
            val = int(text)
            return (val, True) if val >= 0 else (None, False)
        except ValueError:
            return None, False
    return None, False


def _safe_timestamp(raw: Any) -> tuple[float | None, str | None]:
    """Parse a Unix epoch seconds number or ISO-8601 UTC string into (epoch_sec, iso_utc)."""
    if raw is None or isinstance(raw, bool):
        return None, None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            return None, None
        iso = _utc_iso(val)
        return (val, iso) if iso is not None else (None, None)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, None
        norm = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(norm)
        except ValueError:
            return None, None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
        if not math.isfinite(ts) or ts <= 0:
            return None, None
        return ts, dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None, None


def _safe_stat_file(path: Path) -> tuple[bool, int | None, str | None]:
    try:
        st = path.stat()
        return True, int(st.st_size), None
    except FileNotFoundError:
        return False, None, None
    except OSError as exc:
        return True, None, f"{type(exc).__name__}: {exc}"


def _read_json_dict_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"present": False, "status": "missing", "data": None, "error": None}
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return {"present": True, "status": "unreadable", "data": None, "error": f"read_error: {exc}"}
    if not raw.strip():
        return {"present": True, "status": "corrupt", "data": None, "error": "corrupt_json: empty or truncated file"}
    try:
        parsed = json.loads(raw, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, ValueError) as exc:
        detail = f"{exc.msg} (line {exc.lineno})" if isinstance(exc, json.JSONDecodeError) else str(exc)
        return {"present": True, "status": "corrupt", "data": None, "error": f"corrupt_json: {detail}"}
    if not isinstance(parsed, dict):
        return {
            "present": True,
            "status": "invalid_schema",
            "data": None,
            "error": f"invalid_schema: expected JSON object, got {type(parsed).__name__}",
        }
    return {"present": True, "status": "ok", "data": parsed, "error": None}


def _serialized_utf8_bytes(obj: Any) -> int | None:
    try:
        encoded = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return len(encoded.encode("utf-8"))
    except (TypeError, ValueError):
        return None


def _is_eviction_reason(reason: str) -> bool:
    low = reason.strip().lower()
    return low in _EVICTION_REASONS or "eviction" in low


def _inspect_frozen_store(path: Path, label: str, issues: list[str]) -> dict[str, Any]:
    """Inspect FrozenPrefixStore JSON (frozen_prefixes.json or compact_epochs.json)."""
    res = _read_json_dict_safe(path)
    out: dict[str, Any] = {
        "file": label,
        "path": str(path),
        "present": res["present"],
        "status": res["status"],
        "error": res["error"],
        "entries": 0,
        "invalid_entries": 0,
        "max_prefix_len": None,
        "latest_prefix_len": None,
        "total_raw_chars": None,
        "total_out_chars": None,
        "oldest_ts": None,
        "newest_ts": None,
        "oldest_at": None,
        "newest_at": None,
    }
    if res["error"]:
        issues.append(f"{label}: {res['error']}")
    data = res["data"]
    if data is None:
        return out
    if not data:
        out["status"] = "empty"
        return out

    valid_entries = 0
    invalid_entries = 0
    max_len: int | None = None
    raw_sum = 0
    out_sum = 0
    has_raw = False
    has_out = False
    oldest_ts: float | None = None
    newest_ts: float | None = None
    latest_prefix_len: int | None = None

    for _k, entry in data.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("messages"), list):
            invalid_entries += 1
            continue
        plen, plen_ok = _safe_nonneg_int(entry.get("len"))
        if not plen_ok or plen is None:
            invalid_entries += 1
            continue
        valid_entries += 1
        if max_len is None or plen > max_len:
            max_len = plen

        rc, rc_ok = _safe_nonneg_int(entry.get("raw_chars"))
        if rc_ok and rc is not None:
            raw_sum += rc
            has_raw = True
        oc, oc_ok = _safe_nonneg_int(entry.get("out_chars"))
        if oc_ok and oc is not None:
            out_sum += oc
            has_out = True

        ts, _ = _safe_timestamp(entry.get("created_at"))
        if ts is not None:
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
            if newest_ts is None or ts > newest_ts:
                newest_ts = ts
                latest_prefix_len = plen

    if invalid_entries > 0:
        issues.append(f"{label}: {invalid_entries} invalid/legacy entries skipped")

    out["entries"] = valid_entries
    out["invalid_entries"] = invalid_entries
    out["max_prefix_len"] = max_len
    out["latest_prefix_len"] = latest_prefix_len
    out["total_raw_chars"] = raw_sum if has_raw else None
    out["total_out_chars"] = out_sum if has_out else None
    out["oldest_ts"] = oldest_ts
    out["newest_ts"] = newest_ts
    out["oldest_at"] = _utc_iso(oldest_ts)
    out["newest_at"] = _utc_iso(newest_ts)
    return out


def _inspect_session_cache_tracks(path: Path, issues: list[str]) -> dict[str, Any]:
    """Inspect session_cache_tracks.json written by MitmPipeline._save_session_cache_tracks."""
    res = _read_json_dict_safe(path)
    out: dict[str, Any] = {
        "file": SESSION_CACHE_TRACKS_FILE,
        "path": str(path),
        "present": res["present"],
        "status": res["status"],
        "error": res["error"],
        "sessions": {},
        "invalid_entries": 0,
    }
    if res["error"]:
        issues.append(f"{SESSION_CACHE_TRACKS_FILE}: {res['error']}")
    data = res["data"]
    if data is None:
        return out
    if not data:
        out["status"] = "empty"
        return out

    sessions: dict[str, dict[str, Any]] = {}
    invalid_entries = 0

    for skey, tracks in data.items():
        if not isinstance(skey, str) or not skey.strip() or not isinstance(tracks, dict):
            invalid_entries += 1
            continue
        conv_id = skey.strip()
        lane_count = 0
        oldest_ts: float | None = None
        newest_ts: float | None = None
        latest_snap: dict[str, Any] | None = None
        latest_snap_ts: float | None = None

        for _lane_root, snap in tracks.items():
            if not isinstance(snap, dict):
                invalid_entries += 1
                continue
            lane_count += 1
            upd_ts, _ = _safe_timestamp(snap.get("updated_at"))
            peak_ts, _ = _safe_timestamp(snap.get("peak_updated_at"))
            for ts_cand in (upd_ts, peak_ts):
                if ts_cand is not None:
                    if oldest_ts is None or ts_cand < oldest_ts:
                        oldest_ts = ts_cand
                    if newest_ts is None or ts_cand > newest_ts:
                        newest_ts = ts_cand

            if latest_snap is None:
                latest_snap = snap
                latest_snap_ts = upd_ts
            elif upd_ts is not None and (latest_snap_ts is None or upd_ts >= latest_snap_ts):
                latest_snap = snap
                latest_snap_ts = upd_ts
            elif upd_ts is None and latest_snap_ts is None:
                latest_snap = snap

        if lane_count == 0 or latest_snap is None:
            continue

        cb_val, cb_ok = _safe_nonneg_int(latest_snap.get("compact_boundary"))
        if not cb_ok:
            cb_val = None
        msg_hashes = latest_snap.get("msg_hashes")
        msg_count = len(msg_hashes) if isinstance(msg_hashes, list) else None
        ct_val, ct_ok = _safe_nonneg_int(latest_snap.get("cached_tokens"))
        peak_ct_val, peak_ct_ok = _safe_nonneg_int(latest_snap.get("peak_cached_tokens"))
        wire_rw = latest_snap.get("wire_rewritten")

        sessions[conv_id] = {
            "lanes": lane_count,
            "compact_boundary": cb_val,
            "messages_in_track": msg_count,
            "cached_tokens": ct_val if ct_ok else None,
            "peak_cached_tokens": peak_ct_val if peak_ct_ok else None,
            "wire_rewritten": wire_rw if isinstance(wire_rw, bool) else None,
            "oldest_ts": oldest_ts,
            "newest_ts": newest_ts,
        }

    if invalid_entries > 0:
        issues.append(f"{SESSION_CACHE_TRACKS_FILE}: {invalid_entries} invalid entries skipped")

    out["sessions"] = sessions
    out["invalid_entries"] = invalid_entries
    return out


def _parse_tail_frozen_key(k_str: Any) -> tuple[str, int, str] | None:
    if not isinstance(k_str, str):
        return None
    try:
        parsed = json.loads(k_str, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, list) or len(parsed) != 3:
        return None
    scope, idx_raw, chain_hash = parsed[0], parsed[1], parsed[2]
    if not isinstance(scope, str) or not isinstance(chain_hash, str):
        return None
    idx_val, idx_ok = _safe_nonneg_int(idx_raw)
    if not idx_ok or idx_val is None:
        return None
    return scope, idx_val, chain_hash


def _inspect_tail_frozen(path: Path, issues: list[str]) -> dict[str, Any]:
    """Inspect tail_frozen.json written by PrefixRewriter._save_tail_frozen."""
    res = _read_json_dict_safe(path)
    out: dict[str, Any] = {
        "file": TAIL_FROZEN_FILE,
        "path": str(path),
        "present": res["present"],
        "status": res["status"],
        "error": res["error"],
        "sessions": {},
        "unscoped_tail_entries": 0,
        "unscoped_parts_entries": 0,
        "total_tail_entries": 0,
        "total_parts_entries": 0,
        "invalid_entries": 0,
    }
    if res["error"]:
        issues.append(f"{TAIL_FROZEN_FILE}: {res['error']}")
    data = res["data"]
    if data is None:
        return out
    if not data:
        out["status"] = "empty"
        return out

    tail_raw = data.get("tail")
    parts_raw = data.get("parts")
    if tail_raw is None and parts_raw is None:
        out["status"] = "invalid_schema"
        out["error"] = "invalid_schema: missing 'tail' and 'parts' objects"
        issues.append(f"{TAIL_FROZEN_FILE}: {out['error']}")
        return out

    if (tail_raw is not None and not isinstance(tail_raw, dict)) or (
        parts_raw is not None and not isinstance(parts_raw, dict)
    ):
        out["status"] = "invalid_schema"
        out["error"] = "invalid_schema: 'tail' and 'parts' must be JSON objects"
        issues.append(f"{TAIL_FROZEN_FILE}: {out['error']}")
        return out

    sessions: dict[str, dict[str, Any]] = {}
    invalid_entries = 0
    unscoped_tail = 0
    unscoped_parts = 0
    total_tail = 0
    total_parts = 0

    def _ensure_sess(conv_id: str) -> dict[str, Any]:
        rec = sessions.get(conv_id)
        if rec is None:
            rec = {
                "tail_entries": 0,
                "parts_entries": 0,
                "rewritten_entries": 0,
                "unchanged_entries": 0,
                "last_tail_idx": None,
                "last_tail_bytes": None,
                "tail_rewritten_bytes": 0,
                "has_rewritten_bytes": False,
            }
            sessions[conv_id] = rec
        return rec

    if isinstance(tail_raw, dict):
        for k_str, val in tail_raw.items():
            parsed_k = _parse_tail_frozen_key(k_str)
            if parsed_k is None or not isinstance(val, dict):
                invalid_entries += 1
                continue
            scope, idx, _ch = parsed_k
            is_unch = bool(val.get("u"))
            v_dict = val.get("v")
            if not is_unch and not isinstance(v_dict, dict):
                invalid_entries += 1
                continue
            total_tail += 1
            conv_id = scope.split("|", 1)[0].strip()
            if not conv_id:
                unscoped_tail += 1
                continue
            rec = _ensure_sess(conv_id)
            rec["tail_entries"] += 1
            if is_unch:
                rec["unchanged_entries"] += 1
                v_bytes = None
            else:
                rec["rewritten_entries"] += 1
                v_bytes = _serialized_utf8_bytes(v_dict)
                if v_bytes is not None:
                    rec["tail_rewritten_bytes"] += v_bytes
                    rec["has_rewritten_bytes"] = True
            if rec["last_tail_idx"] is None or idx >= int(rec["last_tail_idx"]):
                rec["last_tail_idx"] = idx
                rec["last_tail_bytes"] = v_bytes

    if isinstance(parts_raw, dict):
        for k_str, val in parts_raw.items():
            parsed_k = _parse_tail_frozen_key(k_str)
            if parsed_k is None or not isinstance(val, dict):
                invalid_entries += 1
                continue
            scope, _idx, _ch = parsed_k
            is_unch = bool(val.get("u"))
            v_dict = val.get("v")
            if not is_unch and not isinstance(v_dict, dict):
                invalid_entries += 1
                continue
            total_parts += 1
            conv_id = scope.split("|", 1)[0].strip()
            if not conv_id:
                unscoped_parts += 1
                continue
            rec = _ensure_sess(conv_id)
            rec["parts_entries"] += 1
            if is_unch:
                rec["unchanged_entries"] += 1
            else:
                rec["rewritten_entries"] += 1
                v_bytes = _serialized_utf8_bytes(v_dict)
                if v_bytes is not None:
                    rec["tail_rewritten_bytes"] += v_bytes
                    rec["has_rewritten_bytes"] = True

    if total_tail == 0 and total_parts == 0 and invalid_entries == 0:
        out["status"] = "empty"

    if invalid_entries > 0:
        issues.append(f"{TAIL_FROZEN_FILE}: {invalid_entries} invalid entries skipped")

    out["sessions"] = sessions
    out["unscoped_tail_entries"] = unscoped_tail
    out["unscoped_parts_entries"] = unscoped_parts
    out["total_tail_entries"] = total_tail
    out["total_parts_entries"] = total_parts
    out["invalid_entries"] = invalid_entries
    return out


def _inspect_usage_jsonl(path: Path, issues: list[str]) -> dict[str, Any]:
    """Inspect usage.jsonl written by MitmPipeline._record_usage."""
    out: dict[str, Any] = {
        "file": USAGE_FILE,
        "path": str(path),
        "present": False,
        "status": "missing",
        "error": None,
        "lines_scanned": 0,
        "valid_entries": 0,
        "invalid_lines": 0,
        "sessions": {},
        "global_cache_drop_events": 0,
        "global_eviction_events": 0,
        "global_cache_drop_reasons": {},
        "global_oldest_ts": None,
        "global_newest_ts": None,
    }
    if not path.is_file():
        return out
    out["present"] = True
    try:
        fh = path.open("r", encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        out["status"] = "unreadable"
        out["error"] = f"read_error: {exc}"
        issues.append(f"{USAGE_FILE}: {out['error']}")
        return out

    sessions: dict[str, dict[str, Any]] = {}
    global_reasons: dict[str, int] = {}
    global_drops = 0
    global_evictions = 0
    global_oldest: float | None = None
    global_newest: float | None = None
    lines_scanned = 0
    valid_entries = 0
    invalid_lines = 0

    with fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            lines_scanned += 1
            try:
                row = json.loads(line, parse_constant=_reject_non_finite)
            except (json.JSONDecodeError, ValueError):
                invalid_lines += 1
                continue
            if not isinstance(row, dict):
                invalid_lines += 1
                continue
            valid_entries += 1

            ts, _ = _safe_timestamp(row.get("ts"))
            if ts is not None:
                if global_oldest is None or ts < global_oldest:
                    global_oldest = ts
                if global_newest is None or ts > global_newest:
                    global_newest = ts

            drop_reason = str(row.get("cache_drop_reason") or "").strip()
            is_evict = bool(drop_reason and _is_eviction_reason(drop_reason))
            if drop_reason:
                global_drops += 1
                global_reasons[drop_reason] = global_reasons.get(drop_reason, 0) + 1
                if is_evict:
                    global_evictions += 1

            sid = str(row.get("session_id") or "").strip()
            csid = str(row.get("collab_session_id") or "").strip()
            conv_id = sid or csid
            if not conv_id:
                continue

            budget_shaped = row.get("budget_shaped") is True
            shaping_reason = str(row.get("shaping_reason") or "").strip()
            tail_rw = row.get("tail_rewritten") is True
            mitm_rw = row.get("mitm_rewritten") is True
            wire_rw = row.get("wire_rewritten") is True
            compacted = row.get("compacted") is True
            cb_val, cb_ok = _safe_nonneg_int(row.get("compact_boundary"))
            msgs_val, msgs_ok = _safe_nonneg_int(row.get("messages"))
            has_shaping_activity = (
                budget_shaped
                or bool(shaping_reason)
                or tail_rw
                or mitm_rw
                or wire_rw
                or compacted
                or (cb_ok and cb_val is not None and cb_val > 0)
                or bool(drop_reason)
            )

            rec = sessions.get(conv_id)
            if rec is None:
                rec = {
                    "usage_turns": 0,
                    "has_shaping_activity": False,
                    "budget_shaped_turns": 0,
                    "tail_rewritten_turns": 0,
                    "mitm_rewritten_turns": 0,
                    "wire_rewritten_turns": 0,
                    "compacted_turns": 0,
                    "cache_drop_events": 0,
                    "eviction_events": 0,
                    "cache_drop_reasons": {},
                    "shaping_reasons": {},
                    "last_compact_boundary": None,
                    "last_messages": None,
                    "oldest_ts": None,
                    "newest_ts": None,
                    "alt_ids": set(),
                }
                sessions[conv_id] = rec

            if sid and csid and sid != csid:
                rec["alt_ids"].add(csid)
            rec["usage_turns"] += 1
            if has_shaping_activity:
                rec["has_shaping_activity"] = True
            if budget_shaped:
                rec["budget_shaped_turns"] += 1
            if tail_rw:
                rec["tail_rewritten_turns"] += 1
            if mitm_rw:
                rec["mitm_rewritten_turns"] += 1
            if wire_rw:
                rec["wire_rewritten_turns"] += 1
            if compacted:
                rec["compacted_turns"] += 1
            if shaping_reason:
                rec["shaping_reasons"][shaping_reason] = rec["shaping_reasons"].get(shaping_reason, 0) + 1
            if drop_reason:
                rec["cache_drop_events"] += 1
                rec["cache_drop_reasons"][drop_reason] = rec["cache_drop_reasons"].get(drop_reason, 0) + 1
                if is_evict:
                    rec["eviction_events"] += 1
            if cb_ok and cb_val is not None:
                rec["last_compact_boundary"] = cb_val
            if msgs_ok and msgs_val is not None:
                rec["last_messages"] = msgs_val
            if ts is not None:
                if rec["oldest_ts"] is None or ts < rec["oldest_ts"]:
                    rec["oldest_ts"] = ts
                if rec["newest_ts"] is None or ts > rec["newest_ts"]:
                    rec["newest_ts"] = ts

    if lines_scanned == 0:
        out["status"] = "empty"
    elif valid_entries == 0 and invalid_lines > 0:
        out["status"] = "corrupt"
        out["error"] = f"corrupt_jsonl: all {invalid_lines} lines invalid"
        issues.append(f"{USAGE_FILE}: {out['error']}")
    else:
        out["status"] = "ok"
        if invalid_lines > 0:
            issues.append(f"{USAGE_FILE}: {invalid_lines} malformed lines skipped")

    out["lines_scanned"] = lines_scanned
    out["valid_entries"] = valid_entries
    out["invalid_lines"] = invalid_lines
    out["sessions"] = sessions
    out["global_cache_drop_events"] = global_drops
    out["global_eviction_events"] = global_evictions
    out["global_cache_drop_reasons"] = global_reasons
    out["global_oldest_ts"] = global_oldest
    out["global_newest_ts"] = global_newest
    return out


def _inspect_shaping_config(path: Path, issues: list[str]) -> dict[str, Any]:
    res = _read_json_dict_safe(path)
    out: dict[str, Any] = {
        "file": SHAPING_CONFIG_FILE,
        "path": str(path),
        "present": res["present"],
        "status": res["status"],
        "error": res["error"],
    }
    if res["error"]:
        issues.append(f"{SHAPING_CONFIG_FILE}: {res['error']}")
    elif isinstance(res["data"], dict) and not res["data"]:
        out["status"] = "empty"
    return out


def build_shaper_report(
    mitm_dir: Path | str | None = None,
    *,
    data_dir: Path | str | None = None,
    conversation: str | None = None,
    limit: int = DEFAULT_LIMIT,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a read-only summary of persisted prompt-shaping and tail-condensing state."""
    mdir = resolve_mitm_dir_readonly(mitm_dir, data_dir=data_dir)
    now_ts = float(time.time() if now is None else now)
    limit_val = max(1, int(limit))

    conv_filter = conversation.strip() if isinstance(conversation, str) and conversation.strip() else None
    mode = "conversation" if conv_filter is not None else "summary"

    mitm_dir_exists = mdir.is_dir()
    issues: list[str] = []
    warnings: list[str] = []

    for fname in (
        SESSION_CACHE_TRACKS_FILE,
        TAIL_FROZEN_FILE,
        FROZEN_PREFIXES_FILE,
        COMPACT_EPOCHS_FILE,
        USAGE_FILE,
        SHAPING_CONFIG_FILE,
    ):
        tmp_path = (mdir / fname).with_suffix(".tmp")
        tmp_present, tmp_bytes, tmp_err = _safe_stat_file(tmp_path)
        if tmp_err:
            warnings.append(f"tmp_file_stat_error({tmp_path.name}): {tmp_err}")
        elif tmp_present:
            warnings.append(
                f"concurrent_write_in_progress: {tmp_path.name} exists ({tmp_bytes if tmp_bytes is not None else 'unknown'}B)"
            )

    tracks_info = _inspect_session_cache_tracks(mdir / SESSION_CACHE_TRACKS_FILE, issues)
    tail_info = _inspect_tail_frozen(mdir / TAIL_FROZEN_FILE, issues)
    usage_info = _inspect_usage_jsonl(mdir / USAGE_FILE, issues)
    frozen_info = _inspect_frozen_store(mdir / FROZEN_PREFIXES_FILE, FROZEN_PREFIXES_FILE, issues)
    epochs_info = _inspect_frozen_store(mdir / COMPACT_EPOCHS_FILE, COMPACT_EPOCHS_FILE, issues)
    shaping_cfg_info = _inspect_shaping_config(mdir / SHAPING_CONFIG_FILE, issues)

    all_conv_ids: set[str] = set()
    all_conv_ids.update(tracks_info["sessions"].keys())
    all_conv_ids.update(tail_info["sessions"].keys())
    for cid, urec in usage_info["sessions"].items():
        if urec["has_shaping_activity"]:
            all_conv_ids.add(cid)

    conversations_list: list[dict[str, Any]] = []
    for cid in sorted(all_conv_ids):
        t_rec = tracks_info["sessions"].get(cid)
        tf_rec = tail_info["sessions"].get(cid)
        u_rec = usage_info["sessions"].get(cid)

        if u_rec is None and conv_filter is not None and cid == conv_filter:
            for cand in usage_info["sessions"].values():
                if conv_filter in cand["alt_ids"]:
                    u_rec = cand
                    break

        frozen_prefix_msgs = (
            t_rec["compact_boundary"]
            if t_rec and t_rec.get("compact_boundary") is not None
            else (u_rec.get("last_compact_boundary") if u_rec else None)
        )
        last_tail_bytes = tf_rec["last_tail_bytes"] if tf_rec else None
        last_tail_idx = tf_rec["last_tail_idx"] if tf_rec else None
        tail_entries = tf_rec["tail_entries"] if tf_rec else 0
        parts_entries = tf_rec["parts_entries"] if tf_rec else 0
        tail_rewritten_bytes = (
            tf_rec["tail_rewritten_bytes"] if tf_rec and tf_rec["has_rewritten_bytes"] else None
        )

        ts_candidates: list[float] = []
        for src in (t_rec, u_rec):
            if src:
                if src.get("oldest_ts") is not None:
                    ts_candidates.append(float(src["oldest_ts"]))
                if src.get("newest_ts") is not None:
                    ts_candidates.append(float(src["newest_ts"]))
        c_oldest = min(ts_candidates) if ts_candidates else None
        c_newest = max(ts_candidates) if ts_candidates else None
        c_oldest_age = max(0.0, now_ts - c_oldest) if c_oldest is not None else None
        c_newest_age = max(0.0, now_ts - c_newest) if c_newest is not None else None

        sources: list[str] = []
        if t_rec:
            sources.append("session_cache_tracks")
        if tf_rec:
            sources.append("tail_frozen")
        if u_rec and u_rec["has_shaping_activity"]:
            sources.append("usage")

        conversations_list.append(
            {
                "conversation_id": cid,
                "sources": sources,
                "frozen_prefix_messages": frozen_prefix_msgs,
                "messages_in_track": t_rec["messages_in_track"] if t_rec else (u_rec["last_messages"] if u_rec else None),
                "tail_entries": tail_entries,
                "parts_entries": parts_entries,
                "last_tail_idx": last_tail_idx,
                "last_tail_bytes": last_tail_bytes,
                "tail_rewritten_bytes": tail_rewritten_bytes,
                "budget_shaped_turns": u_rec["budget_shaped_turns"] if u_rec else 0,
                "tail_rewritten_turns": u_rec["tail_rewritten_turns"] if u_rec else 0,
                "wire_rewritten_turns": u_rec["wire_rewritten_turns"] if u_rec else 0,
                "compacted_turns": u_rec["compacted_turns"] if u_rec else 0,
                "cache_drop_events": u_rec["cache_drop_events"] if u_rec else 0,
                "eviction_events": u_rec["eviction_events"] if u_rec else 0,
                "cache_drop_reasons": dict(u_rec["cache_drop_reasons"]) if u_rec else {},
                "cached_tokens": t_rec["cached_tokens"] if t_rec else None,
                "peak_cached_tokens": t_rec["peak_cached_tokens"] if t_rec else None,
                "oldest_state_at": _utc_iso(c_oldest),
                "oldest_state_age_seconds": round(c_oldest_age, 3) if c_oldest_age is not None else None,
                "oldest_state_age": _format_age(c_oldest_age),
                "newest_state_at": _utc_iso(c_newest),
                "newest_state_age_seconds": round(c_newest_age, 3) if c_newest_age is not None else None,
                "newest_state_age": _format_age(c_newest_age),
                "_sort_ts": c_newest if c_newest is not None else -1.0,
            }
        )

    conversations_list.sort(key=lambda c: (-float(c["_sort_ts"]), c["conversation_id"]))
    for c in conversations_list:
        c.pop("_sort_ts", None)

    if conv_filter is not None:
        scoped_conversations = [c for c in conversations_list if c["conversation_id"] == conv_filter]
        if not scoped_conversations:
            for cid, u_rec in usage_info["sessions"].items():
                if conv_filter in u_rec["alt_ids"]:
                    scoped_conversations = [c for c in conversations_list if c["conversation_id"] == cid]
                    break
        found = len(scoped_conversations) > 0
    else:
        scoped_conversations = conversations_list
        found = True

    if mode == "conversation":
        if scoped_conversations:
            c0 = scoped_conversations[0]
            cache_drop_events = c0["cache_drop_events"]
            eviction_events = c0["eviction_events"]
            cache_drop_reasons = dict(c0["cache_drop_reasons"])
            agg_oldest, _ = _safe_timestamp(c0["oldest_state_at"])
            agg_newest, _ = _safe_timestamp(c0["newest_state_at"])
        else:
            cache_drop_events = 0
            eviction_events = 0
            cache_drop_reasons = {}
            agg_oldest = None
            agg_newest = None
    else:
        cache_drop_events = usage_info["global_cache_drop_events"]
        eviction_events = usage_info["global_eviction_events"]
        cache_drop_reasons = dict(usage_info["global_cache_drop_reasons"])
        ts_pool: list[float] = []
        for c in scoped_conversations:
            o_ts, _ = _safe_timestamp(c["oldest_state_at"])
            n_ts, _ = _safe_timestamp(c["newest_state_at"])
            if o_ts is not None:
                ts_pool.append(o_ts)
            if n_ts is not None:
                ts_pool.append(n_ts)
        for g_ts in (
            usage_info["global_oldest_ts"],
            usage_info["global_newest_ts"],
            frozen_info["oldest_ts"],
            frozen_info["newest_ts"],
            epochs_info["oldest_ts"],
            epochs_info["newest_ts"],
        ):
            if g_ts is not None:
                ts_pool.append(float(g_ts))
        agg_oldest = min(ts_pool) if ts_pool else None
        agg_newest = max(ts_pool) if ts_pool else None

    oldest_age_sec = max(0.0, now_ts - agg_oldest) if agg_oldest is not None else None
    newest_age_sec = max(0.0, now_ts - agg_newest) if agg_newest is not None else None

    file_statuses = {
        SESSION_CACHE_TRACKS_FILE: {"status": tracks_info["status"], "error": tracks_info["error"]},
        TAIL_FROZEN_FILE: {"status": tail_info["status"], "error": tail_info["error"]},
        FROZEN_PREFIXES_FILE: {"status": frozen_info["status"], "error": frozen_info["error"]},
        COMPACT_EPOCHS_FILE: {"status": epochs_info["status"], "error": epochs_info["error"]},
        USAGE_FILE: {"status": usage_info["status"], "error": usage_info["error"]},
        SHAPING_CONFIG_FILE: {"status": shaping_cfg_info["status"], "error": shaping_cfg_info["error"]},
    }

    has_file_errors = any(
        info["status"] in {"corrupt", "invalid_schema", "unreadable"}
        for info in file_statuses.values()
    )
    has_issues = has_file_errors or len(issues) > 0 or len(warnings) > 0 or (mode == "conversation" and not found)
    exit_code = 1 if has_issues else 0

    returned_conversations = scoped_conversations[:limit_val] if mode == "summary" else scoped_conversations

    return {
        "schema_version": 1,
        "generated_at": _utc_iso(now_ts),
        "mode": mode,
        "requested_conversation": conv_filter,
        "found": found,
        "mitm_dir": str(mdir),
        "mitm_dir_exists": mitm_dir_exists,
        "limit": limit_val,
        "summary": {
            "conversations_with_shaping": len(scoped_conversations),
            "returned_conversations": len(returned_conversations),
            "tail_frozen_total_entries": tail_info["total_tail_entries"],
            "tail_frozen_parts_entries": tail_info["total_parts_entries"],
            "tail_frozen_unscoped_entries": tail_info["unscoped_tail_entries"] + tail_info["unscoped_parts_entries"],
            "frozen_prefix_store_entries": frozen_info["entries"],
            "frozen_prefix_max_len": frozen_info["max_prefix_len"],
            "frozen_prefix_latest_len": frozen_info["latest_prefix_len"],
            "compact_epoch_store_entries": epochs_info["entries"],
            "compact_epoch_max_len": epochs_info["max_prefix_len"],
            "cache_drop_events": cache_drop_events,
            "eviction_events": eviction_events,
            "cache_drop_reasons": cache_drop_reasons,
            "oldest_state_at": _utc_iso(agg_oldest),
            "oldest_state_age_seconds": round(oldest_age_sec, 3) if oldest_age_sec is not None else None,
            "oldest_state_age": _format_age(oldest_age_sec),
            "newest_state_at": _utc_iso(agg_newest),
            "newest_state_age_seconds": round(newest_age_sec, 3) if newest_age_sec is not None else None,
            "newest_state_age": _format_age(newest_age_sec),
        },
        "conversations": returned_conversations,
        "stores": {
            "frozen_prefixes": {
                "status": frozen_info["status"],
                "entries": frozen_info["entries"],
                "invalid_entries": frozen_info["invalid_entries"],
                "max_prefix_len": frozen_info["max_prefix_len"],
                "latest_prefix_len": frozen_info["latest_prefix_len"],
                "total_raw_chars": frozen_info["total_raw_chars"],
                "total_out_chars": frozen_info["total_out_chars"],
                "oldest_at": frozen_info["oldest_at"],
                "newest_at": frozen_info["newest_at"],
            },
            "compact_epochs": {
                "status": epochs_info["status"],
                "entries": epochs_info["entries"],
                "invalid_entries": epochs_info["invalid_entries"],
                "max_prefix_len": epochs_info["max_prefix_len"],
                "latest_prefix_len": epochs_info["latest_prefix_len"],
                "total_raw_chars": epochs_info["total_raw_chars"],
                "total_out_chars": epochs_info["total_out_chars"],
                "oldest_at": epochs_info["oldest_at"],
                "newest_at": epochs_info["newest_at"],
            },
        },
        "files": file_statuses,
        "issues": issues,
        "warnings": warnings,
        "exit_code": exit_code,
    }


def _short_id(cid: str, max_len: int = 20) -> str:
    if len(cid) <= max_len:
        return cid
    return cid[: max_len - 3] + "..."


def format_shaper_report(report: dict[str, Any]) -> str:
    """Format a compact human-readable shaper report."""
    s = report["summary"]
    lines: list[str] = []
    if report["mode"] == "conversation":
        lines.append(f"FrostByte Shaper Report (conversation={report['requested_conversation']})")
    else:
        lines.append("FrostByte Shaper Report (aggregate)")
    lines.append(f"mitm_dir: {report['mitm_dir']} (exists={report['mitm_dir_exists']})")

    if report["mode"] == "conversation" and not report["found"]:
        lines.append("status: not_found")
    else:
        lines.append(
            f"conversations={s['conversations_with_shaping']} "
            f"cache_drops={s['cache_drop_events']} (evictions={s['eviction_events']}) "
            f"oldest_age={s['oldest_state_age']} newest_age={s['newest_state_age']}"
        )

    lines.append(
        f"stores: frozen_prefixes={s['frozen_prefix_store_entries']} (max_len={s['frozen_prefix_max_len']}) "
        f"compact_epochs={s['compact_epoch_store_entries']} "
        f"tail_frozen={s['tail_frozen_total_entries']}t/{s['tail_frozen_parts_entries']}p"
    )

    if s["cache_drop_reasons"]:
        reasons_str = ", ".join(f"{k}={v}" for k, v in sorted(s["cache_drop_reasons"].items()))
        lines.append(f"drop_reasons: {reasons_str}")

    convs = report.get("conversations") or []
    if convs:
        lines.append(f"conversations ({len(convs)}/{s['conversations_with_shaping']}):")
        for c in convs:
            fp = c["frozen_prefix_messages"]
            fp_str = str(fp) if fp is not None else "-"
            lt_b = c["last_tail_bytes"]
            lt_str = f"{lt_b}B" if lt_b is not None else "-"
            lines.append(
                f"  - {_short_id(c['conversation_id'])}: frozen_prefix={fp_str} "
                f"tail_entries={c['tail_entries']} last_tail={lt_str} "
                f"wire_rewrites={c.get('wire_rewritten_turns', 0)} "
                f"drops={c['cache_drop_events']} evictions={c['eviction_events']} "
                f"age={c['oldest_state_age']}..{c['newest_state_age']}"
            )

    if report.get("issues"):
        lines.append("issues: " + "; ".join(report["issues"]))
    if report.get("warnings"):
        lines.append("warnings: " + "; ".join(report["warnings"]))

    return "\n".join(lines)
