"""Read-only MITM epoch, compaction, savings, and frozen-prefix report for FrostByte."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from typing import Any

from .state_store import resolve_mitm_dir

DEFAULT_LIMIT = 20

CODEX_CHAIN_STATE_FILE = "codex_chain_state.json"
COMPACT_EPOCHS_FILE = "compact_epochs.json"
FROZEN_PREFIXES_FILE = "frozen_prefixes.json"
LEDGER_FILE = "ledger.jsonl"
SESSION_CACHE_TRACKS_FILE = "session_cache_tracks.json"


def resolve_mitm_dir_readonly(mitm_dir: Path | str | None = None) -> Path:
    """Resolve the MITM persistence directory without creating directories or files."""
    if mitm_dir is not None:
        return Path(mitm_dir).expanduser()
    env_mitm = (os.environ.get("FROSTBYTE_MITM_DIR") or "").strip()
    if env_mitm:
        return Path(env_mitm).expanduser()
    return resolve_mitm_dir()


def _utc_iso(ts: float | None) -> str | None:
    if ts is None or not math.isfinite(ts):
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return None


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
    """Parse a Unix timestamp or ISO-8601 UTC string into (epoch_sec, iso_utc)."""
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


def _inspect_frozen_store(path: Path, label: str, issues: list[str]) -> dict[str, Any]:
    """Read a FrozenPrefixStore JSON file (frozen_prefixes.json or compact_epochs.json)."""
    res = _read_json_dict_safe(path)
    base: dict[str, Any] = {
        "present": res["present"],
        "status": res["status"],
        "error": res["error"],
        "entry_count": 0,
        "invalid_entries": 0,
        "max_boundary": 0,
        "total_raw_chars": 0,
        "total_out_chars": 0,
        "total_saved_chars": 0,
        "est_tokens_saved": 0,
        "latest_created_at": None,
        "latest_created_ts": None,
    }
    if res["error"]:
        issues.append(f"{label}: {res['error']}")
        return base
    data = res["data"]
    if not isinstance(data, dict):
        return base
    if len(data) == 0:
        base["status"] = "empty"
        return base

    valid_count = 0
    invalid_entries = 0
    max_boundary = 0
    raw_sum = 0
    out_sum = 0
    saved_sum = 0
    latest_ts: float | None = None
    latest_iso: str | None = None

    for _key, entry in data.items():
        if not isinstance(entry, dict):
            invalid_entries += 1
            continue
        valid_count += 1
        boundary, boundary_ok = _safe_nonneg_int(entry.get("len"))
        if not boundary_ok:
            invalid_entries += 1
        elif boundary is not None and boundary > max_boundary:
            max_boundary = boundary

        raw_c, raw_ok = _safe_nonneg_int(entry.get("raw_chars"))
        out_c, out_ok = _safe_nonneg_int(entry.get("out_chars"))
        if raw_ok and out_ok and raw_c is not None and out_c is not None:
            raw_sum += raw_c
            out_sum += out_c
            if raw_c >= out_c:
                saved_sum += raw_c - out_c
        elif not raw_ok or not out_ok:
            invalid_entries += 1

        cts, ciso = _safe_timestamp(entry.get("created_at"))
        if cts is not None and (latest_ts is None or cts > latest_ts):
            latest_ts = cts
            latest_iso = ciso

    if invalid_entries > 0:
        issues.append(f"{label}: {invalid_entries} entry(s) with unexpected schema or field types")
    if valid_count == 0 and invalid_entries > 0:
        base["status"] = "invalid_schema"

    base.update(
        {
            "entry_count": valid_count,
            "invalid_entries": invalid_entries,
            "max_boundary": max_boundary,
            "total_raw_chars": raw_sum,
            "total_out_chars": out_sum,
            "total_saved_chars": saved_sum,
            "est_tokens_saved": saved_sum // 4,
            "latest_created_at": latest_iso,
            "latest_created_ts": latest_ts,
        }
    )
    return base


def _inspect_codex_chains(path: Path, issues: list[str]) -> dict[str, Any]:
    """Read codex_chain_state.json written by CodexChainManager."""
    res = _read_json_dict_safe(path)
    out: dict[str, Any] = {
        "present": res["present"],
        "status": res["status"],
        "error": res["error"],
        "invalid_entries": 0,
        "conversations": {},
        "total_resets": 0,
        "total_tokens_saved_est": 0,
        "max_active_epoch": None,
        "latest_reset_ts": None,
        "latest_reset_iso": None,
    }
    if res["error"]:
        issues.append(f"{CODEX_CHAIN_STATE_FILE}: {res['error']}")
        return out
    data = res["data"]
    if not isinstance(data, dict):
        return out
    if len(data) == 0:
        out["status"] = "empty"
        return out

    invalid_entries = 0
    total_resets = 0
    total_tokens_saved = 0
    max_epoch: int | None = None
    latest_reset_ts: float | None = None
    latest_reset_iso: str | None = None
    convs: dict[str, dict[str, Any]] = {}

    for key, val in data.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(val, dict):
            invalid_entries += 1
            continue
        conv_id = str(val.get("session_pin_key") or key).strip() or key.strip()

        active_epoch, epoch_ok = _safe_nonneg_int(val.get("active_epoch"))
        reset_count, reset_ok = _safe_nonneg_int(val.get("reset_count"))
        tokens_saved, saved_ok = _safe_nonneg_int(val.get("total_tokens_saved_est"))
        delta_turns, delta_ok = _safe_nonneg_int(val.get("delta_turns"))
        last_pt, pt_ok = _safe_nonneg_int(val.get("last_prompt_tokens"))

        if not (epoch_ok and reset_ok and saved_ok and delta_ok and pt_ok):
            invalid_entries += 1

        if active_epoch is not None:
            max_epoch = active_epoch if max_epoch is None else max(max_epoch, active_epoch)
        if reset_count is not None:
            total_resets += reset_count
        if tokens_saved is not None:
            total_tokens_saved += tokens_saved

        wall_ts, wall_iso = _safe_timestamp(val.get("last_response_wall"))
        touch_ts, touch_iso = _safe_timestamp(val.get("last_touched"))
        act_ts = wall_ts
        act_iso = wall_iso
        if touch_ts is not None and (act_ts is None or touch_ts > act_ts):
            act_ts = touch_ts
            act_iso = touch_iso

        if (reset_count or 0) > 0 and act_ts is not None:
            if latest_reset_ts is None or act_ts > latest_reset_ts:
                latest_reset_ts = act_ts
                latest_reset_iso = act_iso

        model = val.get("model")
        model_str = str(model).strip() if isinstance(model, str) else ""

        convs[conv_id] = {
            "conversation_id": conv_id,
            "active_epoch": active_epoch,
            "reset_count": reset_count,
            "tokens_saved_est": tokens_saved,
            "model": model_str,
            "delta_turns": delta_turns,
            "last_prompt_tokens": last_pt,
            "has_pending_summary": isinstance(val.get("pending_summary"), dict),
            "last_activity_ts": act_ts,
            "last_activity_at": act_iso,
        }

    if invalid_entries > 0:
        issues.append(f"{CODEX_CHAIN_STATE_FILE}: {invalid_entries} entry(s) with unexpected schema or field types")
    if not convs and invalid_entries > 0:
        out["status"] = "invalid_schema"

    out.update(
        {
            "invalid_entries": invalid_entries,
            "conversations": convs,
            "total_resets": total_resets,
            "total_tokens_saved_est": total_tokens_saved,
            "max_active_epoch": max_epoch,
            "latest_reset_ts": latest_reset_ts,
            "latest_reset_iso": latest_reset_iso,
        }
    )
    return out


def _inspect_ledger(path: Path, issues: list[str]) -> dict[str, Any]:
    """Stream-inspect mitm ledger.jsonl for compaction timestamps, savings, and frozen hits."""
    out: dict[str, Any] = {
        "present": False,
        "status": "missing",
        "error": None,
        "total_lines": 0,
        "valid_entries": 0,
        "corrupt_lines": 0,
        "compaction_events": 0,
        "codex_chain_resets": 0,
        "frozen_hits": 0,
        "chars_saved": 0,
        "est_tokens_saved": 0,
        "compact_chars_saved": 0,
        "prefix_saved_chars": 0,
        "last_compaction_ts": None,
        "last_compaction_at": None,
        "last_compaction_model": "",
        "last_compaction_session_id": "",
        "by_session": {},
    }
    if not path.is_file():
        return out
    out["present"] = True

    total_lines = 0
    valid_entries = 0
    corrupt_lines = 0
    compaction_events = 0
    codex_chain_resets = 0
    frozen_hits = 0
    chars_saved = 0
    compact_chars_saved = 0
    prefix_saved_chars = 0
    last_cmp_ts: float | None = None
    last_cmp_iso: str | None = None
    last_cmp_model = ""
    last_cmp_sid = ""
    by_session: dict[str, dict[str, Any]] = {}

    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                total_lines += 1
                try:
                    obj = json.loads(stripped, parse_constant=_reject_non_finite)
                except (json.JSONDecodeError, ValueError):
                    corrupt_lines += 1
                    continue
                if not isinstance(obj, dict):
                    corrupt_lines += 1
                    continue
                valid_entries += 1

                stage = str(obj.get("stage") or "").strip()
                if stage == "frozen_hit":
                    frozen_hits += 1

                is_codex_reset = bool(obj.get("codex_chain_reset"))
                if is_codex_reset:
                    codex_chain_resets += 1

                is_compacted = bool(obj.get("compacted")) or is_codex_reset or stage == "compacted"
                ts_val, ts_iso = _safe_timestamp(obj.get("ts"))

                raw_c, raw_ok = _safe_nonneg_int(obj.get("raw_chars"))
                out_c, out_ok = _safe_nonneg_int(obj.get("out_chars"))
                tail_raw, tr_ok = _safe_nonneg_int(obj.get("tail_raw_chars"))
                tail_out, to_ok = _safe_nonneg_int(obj.get("tail_out_chars"))

                entry_saved = 0
                if raw_ok and out_ok and raw_c is not None and out_c is not None and raw_c >= out_c:
                    entry_saved += raw_c - out_c
                if tr_ok and to_ok and tail_raw is not None and tail_out is not None and tail_raw >= tail_out:
                    entry_saved += tail_raw - tail_out
                chars_saved += entry_saved

                cmp_raw, cr_ok = _safe_nonneg_int(obj.get("compact_raw_chars"))
                cmp_out, co_ok = _safe_nonneg_int(obj.get("compact_out_chars"))
                if cr_ok and co_ok and cmp_raw is not None and cmp_out is not None and cmp_raw > 0 and cmp_raw >= cmp_out:
                    compact_chars_saved += cmp_raw - cmp_out

                pref_saved, ps_ok = _safe_nonneg_int(obj.get("prefix_saved_chars"))
                if ps_ok and pref_saved is not None:
                    prefix_saved_chars += pref_saved

                model = str(obj.get("model") or "").strip() if isinstance(obj.get("model"), str) else ""
                sid = str(obj.get("session_id") or "").strip() if isinstance(obj.get("session_id"), str) else ""

                if is_compacted:
                    compaction_events += 1
                    if ts_val is not None and (last_cmp_ts is None or ts_val > last_cmp_ts):
                        last_cmp_ts = ts_val
                        last_cmp_iso = ts_iso
                        last_cmp_model = model
                        last_cmp_sid = sid

                if sid:
                    sb = by_session.get(sid)
                    if sb is None:
                        sb = {
                            "compaction_events": 0,
                            "chars_saved": 0,
                            "last_compaction_ts": None,
                            "last_compaction_at": None,
                            "last_activity_ts": None,
                            "last_activity_at": None,
                            "latest_codex_chain_epoch": None,
                            "model": "",
                        }
                        by_session[sid] = sb
                    sb["chars_saved"] += entry_saved
                    if model:
                        sb["model"] = model
                    if ts_val is not None and (sb["last_activity_ts"] is None or ts_val > sb["last_activity_ts"]):
                        sb["last_activity_ts"] = ts_val
                        sb["last_activity_at"] = ts_iso
                    c_epoch, ce_ok = _safe_nonneg_int(obj.get("codex_chain_epoch"))
                    if ce_ok and c_epoch is not None and c_epoch > 0:
                        prev_e = sb["latest_codex_chain_epoch"]
                        sb["latest_codex_chain_epoch"] = c_epoch if prev_e is None else max(prev_e, c_epoch)
                    if is_compacted:
                        sb["compaction_events"] += 1
                        if ts_val is not None and (sb["last_compaction_ts"] is None or ts_val > sb["last_compaction_ts"]):
                            sb["last_compaction_ts"] = ts_val
                            sb["last_compaction_at"] = ts_iso
    except OSError as exc:
        out["status"] = "unreadable"
        out["error"] = f"read_error: {exc}"
        issues.append(f"{LEDGER_FILE}: {out['error']}")
        return out

    if corrupt_lines > 0:
        issues.append(f"{LEDGER_FILE}: {corrupt_lines} corrupt or non-object line(s) skipped")

    if valid_entries == 0 and corrupt_lines > 0:
        status = "corrupt"
    elif valid_entries == 0:
        status = "empty"
    else:
        status = "ok"

    out.update(
        {
            "status": status,
            "total_lines": total_lines,
            "valid_entries": valid_entries,
            "corrupt_lines": corrupt_lines,
            "compaction_events": compaction_events,
            "codex_chain_resets": codex_chain_resets,
            "frozen_hits": frozen_hits,
            "chars_saved": chars_saved,
            "est_tokens_saved": chars_saved // 4,
            "compact_chars_saved": compact_chars_saved,
            "prefix_saved_chars": prefix_saved_chars,
            "last_compaction_ts": last_cmp_ts,
            "last_compaction_at": last_cmp_iso,
            "last_compaction_model": last_cmp_model,
            "last_compaction_session_id": last_cmp_sid,
            "by_session": by_session,
        }
    )
    return out


def _inspect_session_cache_tracks(path: Path, issues: list[str]) -> dict[str, Any]:
    """Read session_cache_tracks.json for supplemental per-conversation compact_boundary."""
    res = _read_json_dict_safe(path)
    out: dict[str, Any] = {
        "present": res["present"],
        "status": res["status"],
        "error": res["error"],
        "sessions": {},
    }
    if res["error"]:
        issues.append(f"{SESSION_CACHE_TRACKS_FILE}: {res['error']}")
        return out
    data = res["data"]
    if not isinstance(data, dict):
        return out
    if len(data) == 0:
        out["status"] = "empty"
        return out

    sessions: dict[str, dict[str, Any]] = {}
    for skey, tracks in data.items():
        if not isinstance(skey, str) or not skey.strip() or not isinstance(tracks, dict):
            continue
        latest_ts: float | None = None
        latest_iso: str | None = None
        max_boundary: int | None = None
        for _lane, snap in tracks.items():
            if not isinstance(snap, dict):
                continue
            uts, uiso = _safe_timestamp(snap.get("updated_at"))
            if uts is not None and (latest_ts is None or uts > latest_ts):
                latest_ts = uts
                latest_iso = uiso
            cb, cb_ok = _safe_nonneg_int(snap.get("compact_boundary"))
            if cb_ok and cb is not None and cb > 0:
                max_boundary = cb if max_boundary is None else max(max_boundary, cb)
        sessions[skey.strip()] = {
            "updated_ts": latest_ts,
            "updated_at": latest_iso,
            "compact_boundary": max_boundary,
        }
    out["sessions"] = sessions
    return out


def build_epoch_report(
    mitm_dir: Path | str | None = None,
    *,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Build a read-only summary of persisted MITM epoch/compaction state."""
    eff_limit = max(1, int(limit))
    mdir = resolve_mitm_dir_readonly(mitm_dir)
    issues: list[str] = []

    if not mdir.exists():
        return {
            "generated_at": _utc_iso(datetime.now(timezone.utc).timestamp()),
            "mitm_dir": str(mdir),
            "mitm_dir_exists": False,
            "status": "missing",
            "summary": {
                "active_conversations": 0,
                "conversations_with_active_epoch": 0,
                "max_active_epoch": None,
                "total_codex_resets": 0,
                "compact_epoch_entries": 0,
                "ledger_compaction_events": 0,
                "last_compaction_at": None,
                "last_compaction_source": None,
            },
            "savings": {
                "codex_chain_tokens_saved_est": 0,
                "compact_epochs_chars_saved": 0,
                "frozen_prefixes_chars_saved": 0,
                "ledger_chars_saved": 0,
                "ledger_est_tokens_saved": 0,
                "ledger_compact_chars_saved": 0,
                "ledger_prefix_saved_chars": 0,
            },
            "frozen_prefixes": {
                "present": False,
                "status": "missing",
                "entry_count": 0,
                "invalid_entries": 0,
                "max_boundary": 0,
                "total_raw_chars": 0,
                "total_out_chars": 0,
                "total_saved_chars": 0,
                "est_tokens_saved": 0,
                "latest_created_at": None,
                "ledger_frozen_hits": 0,
            },
            "conversations": [],
            "conversations_total": 0,
            "conversations_truncated": False,
            "files": {
                CODEX_CHAIN_STATE_FILE: {"present": False, "status": "missing", "error": None},
                COMPACT_EPOCHS_FILE: {"present": False, "status": "missing", "error": None},
                FROZEN_PREFIXES_FILE: {"present": False, "status": "missing", "error": None},
                LEDGER_FILE: {"present": False, "status": "missing", "error": None},
                SESSION_CACHE_TRACKS_FILE: {"present": False, "status": "missing", "error": None},
            },
            "issues": [],
        }

    codex = _inspect_codex_chains(mdir / CODEX_CHAIN_STATE_FILE, issues)
    compact_epochs = _inspect_frozen_store(mdir / COMPACT_EPOCHS_FILE, COMPACT_EPOCHS_FILE, issues)
    frozen_prefixes = _inspect_frozen_store(mdir / FROZEN_PREFIXES_FILE, FROZEN_PREFIXES_FILE, issues)
    ledger = _inspect_ledger(mdir / LEDGER_FILE, issues)
    cache_tracks = _inspect_session_cache_tracks(mdir / SESSION_CACHE_TRACKS_FILE, issues)

    conv_map: dict[str, dict[str, Any]] = {}
    for cid, cinfo in codex["conversations"].items():
        conv_map[cid] = {
            "conversation_id": cid,
            "sources": [CODEX_CHAIN_STATE_FILE],
            "active_epoch": cinfo["active_epoch"],
            "reset_count": cinfo["reset_count"],
            "model": cinfo["model"],
            "tokens_saved_est": cinfo["tokens_saved_est"],
            "chars_saved": None,
            "last_compaction_at": cinfo["last_activity_at"] if (cinfo["reset_count"] or 0) > 0 else None,
            "_last_compaction_ts": cinfo["last_activity_ts"] if (cinfo["reset_count"] or 0) > 0 else None,
            "last_activity_at": cinfo["last_activity_at"],
            "_last_activity_ts": cinfo["last_activity_ts"],
            "compact_boundary": None,
            "has_pending_summary": cinfo["has_pending_summary"],
        }

    for sid, sinfo in ledger["by_session"].items():
        existing = conv_map.get(sid)
        has_epoch_or_compaction = (
            sinfo["compaction_events"] > 0 or sinfo["latest_codex_chain_epoch"] is not None
        )
        if existing is None and not has_epoch_or_compaction:
            continue
        if existing is None:
            existing = {
                "conversation_id": sid,
                "sources": [LEDGER_FILE],
                "active_epoch": sinfo["latest_codex_chain_epoch"],
                "reset_count": sinfo["compaction_events"],
                "model": sinfo["model"],
                "tokens_saved_est": sinfo["chars_saved"] // 4,
                "chars_saved": sinfo["chars_saved"],
                "last_compaction_at": sinfo["last_compaction_at"],
                "_last_compaction_ts": sinfo["last_compaction_ts"],
                "last_activity_at": sinfo["last_activity_at"],
                "_last_activity_ts": sinfo["last_activity_ts"],
                "compact_boundary": None,
                "has_pending_summary": False,
            }
            conv_map[sid] = existing
        else:
            existing["sources"].append(LEDGER_FILE)
            existing["chars_saved"] = sinfo["chars_saved"]
            if not existing["model"] and sinfo["model"]:
                existing["model"] = sinfo["model"]
            if sinfo["last_compaction_ts"] is not None and (
                existing["_last_compaction_ts"] is None
                or sinfo["last_compaction_ts"] > existing["_last_compaction_ts"]
            ):
                existing["_last_compaction_ts"] = sinfo["last_compaction_ts"]
                existing["last_compaction_at"] = sinfo["last_compaction_at"]
            if sinfo["last_activity_ts"] is not None and (
                existing["_last_activity_ts"] is None
                or sinfo["last_activity_ts"] > existing["_last_activity_ts"]
            ):
                existing["_last_activity_ts"] = sinfo["last_activity_ts"]
                existing["last_activity_at"] = sinfo["last_activity_at"]

    for skey, tinfo in cache_tracks["sessions"].items():
        existing = conv_map.get(skey)
        if existing is not None:
            existing["sources"].append(SESSION_CACHE_TRACKS_FILE)
            if tinfo["compact_boundary"] is not None:
                existing["compact_boundary"] = tinfo["compact_boundary"]
        elif tinfo["compact_boundary"] is not None:
            conv_map[skey] = {
                "conversation_id": skey,
                "sources": [SESSION_CACHE_TRACKS_FILE],
                "active_epoch": None,
                "reset_count": None,
                "model": "",
                "tokens_saved_est": None,
                "chars_saved": None,
                "last_compaction_at": None,
                "_last_compaction_ts": None,
                "last_activity_at": tinfo["updated_at"],
                "_last_activity_ts": tinfo["updated_ts"],
                "compact_boundary": tinfo["compact_boundary"],
                "has_pending_summary": False,
            }

    conversations_sorted = sorted(
        conv_map.values(),
        key=lambda c: (
            -(c["active_epoch"] if c["active_epoch"] is not None else -1),
            -(c["_last_activity_ts"] if c["_last_activity_ts"] is not None else -1.0),
            c["conversation_id"],
        ),
    )
    conversations_total = len(conversations_sorted)
    conversations_out = []
    for c in conversations_sorted[:eff_limit]:
        cleaned = {k: v for k, v in c.items() if not k.startswith("_")}
        conversations_out.append(cleaned)

    candidates: list[tuple[float, str, str]] = []
    if ledger["last_compaction_ts"] is not None and ledger["last_compaction_at"]:
        candidates.append((ledger["last_compaction_ts"], ledger["last_compaction_at"], LEDGER_FILE))
    if compact_epochs["latest_created_ts"] is not None and compact_epochs["latest_created_at"]:
        candidates.append((compact_epochs["latest_created_ts"], compact_epochs["latest_created_at"], COMPACT_EPOCHS_FILE))
    if codex["latest_reset_ts"] is not None and codex["latest_reset_iso"]:
        candidates.append((codex["latest_reset_ts"], codex["latest_reset_iso"], CODEX_CHAIN_STATE_FILE))
    if candidates:
        _, last_compaction_at, last_compaction_source = max(candidates, key=lambda x: x[0])
    else:
        last_compaction_at = None
        last_compaction_source = None

    convs_with_active_epoch = sum(
        1 for c in conv_map.values() if c["active_epoch"] is not None and c["active_epoch"] > 0
    )
    max_active_epoch = codex["max_active_epoch"]
    for c in conv_map.values():
        if c["active_epoch"] is not None:
            max_active_epoch = (
                c["active_epoch"] if max_active_epoch is None else max(max_active_epoch, c["active_epoch"])
            )

    has_any_epoch_data = bool(
        conversations_total > 0
        or compact_epochs["entry_count"] > 0
        or frozen_prefixes["entry_count"] > 0
        or ledger["compaction_events"] > 0
        or ledger["frozen_hits"] > 0
    )
    if issues:
        overall_status = "degraded"
    elif has_any_epoch_data:
        overall_status = "ok"
    else:
        overall_status = "no_epochs"

    return {
        "generated_at": _utc_iso(datetime.now(timezone.utc).timestamp()),
        "mitm_dir": str(mdir),
        "mitm_dir_exists": True,
        "status": overall_status,
        "summary": {
            "active_conversations": conversations_total,
            "conversations_with_active_epoch": convs_with_active_epoch,
            "max_active_epoch": max_active_epoch,
            "total_codex_resets": codex["total_resets"],
            "compact_epoch_entries": compact_epochs["entry_count"],
            "ledger_compaction_events": ledger["compaction_events"],
            "last_compaction_at": last_compaction_at,
            "last_compaction_source": last_compaction_source,
        },
        "savings": {
            "codex_chain_tokens_saved_est": codex["total_tokens_saved_est"],
            "compact_epochs_chars_saved": compact_epochs["total_saved_chars"],
            "frozen_prefixes_chars_saved": frozen_prefixes["total_saved_chars"],
            "ledger_chars_saved": ledger["chars_saved"],
            "ledger_est_tokens_saved": ledger["est_tokens_saved"],
            "ledger_compact_chars_saved": ledger["compact_chars_saved"],
            "ledger_prefix_saved_chars": ledger["prefix_saved_chars"],
        },
        "frozen_prefixes": {
            "present": frozen_prefixes["present"],
            "status": frozen_prefixes["status"],
            "entry_count": frozen_prefixes["entry_count"],
            "invalid_entries": frozen_prefixes["invalid_entries"],
            "max_boundary": frozen_prefixes["max_boundary"],
            "total_raw_chars": frozen_prefixes["total_raw_chars"],
            "total_out_chars": frozen_prefixes["total_out_chars"],
            "total_saved_chars": frozen_prefixes["total_saved_chars"],
            "est_tokens_saved": frozen_prefixes["est_tokens_saved"],
            "latest_created_at": frozen_prefixes["latest_created_at"],
            "ledger_frozen_hits": ledger["frozen_hits"],
        },
        "conversations": conversations_out,
        "conversations_total": conversations_total,
        "conversations_truncated": conversations_total > eff_limit,
        "files": {
            CODEX_CHAIN_STATE_FILE: {
                "present": codex["present"],
                "status": codex["status"],
                "error": codex["error"],
                "invalid_entries": codex["invalid_entries"],
            },
            COMPACT_EPOCHS_FILE: {
                "present": compact_epochs["present"],
                "status": compact_epochs["status"],
                "error": compact_epochs["error"],
                "entry_count": compact_epochs["entry_count"],
                "invalid_entries": compact_epochs["invalid_entries"],
            },
            FROZEN_PREFIXES_FILE: {
                "present": frozen_prefixes["present"],
                "status": frozen_prefixes["status"],
                "error": frozen_prefixes["error"],
                "entry_count": frozen_prefixes["entry_count"],
                "invalid_entries": frozen_prefixes["invalid_entries"],
            },
            LEDGER_FILE: {
                "present": ledger["present"],
                "status": ledger["status"],
                "error": ledger["error"],
                "valid_entries": ledger["valid_entries"],
                "corrupt_lines": ledger["corrupt_lines"],
            },
            SESSION_CACHE_TRACKS_FILE: {
                "present": cache_tracks["present"],
                "status": cache_tracks["status"],
                "error": cache_tracks["error"],
            },
        },
        "issues": issues,
    }


def _short_id(val: str, max_len: int = 28) -> str:
    if len(val) <= max_len:
        return val
    return val[: max(1, max_len - 1)] + "…"


def format_epoch_report(report: dict[str, Any]) -> str:
    """Format an epoch report dictionary into concise, human-readable text."""
    lines: list[str] = []
    status = str(report.get("status") or "unknown")
    mdir = str(report.get("mitm_dir") or "")
    lines.append(f"FrostByte MITM Epoch Report [{status}]")
    lines.append(f"MITM dir: {mdir}")

    if not report.get("mitm_dir_exists"):
        lines.append("Status: MITM directory does not exist yet (0 epochs recorded).")
        return "\n".join(lines)

    summary = report.get("summary") or {}
    savings = report.get("savings") or {}
    frozen = report.get("frozen_prefixes") or {}
    convs = report.get("conversations") or []
    issues = report.get("issues") or []

    if status == "no_epochs" and not issues:
        lines.append("Epochs: none recorded yet across MITM state files.")
    else:
        max_ep = summary.get("max_active_epoch")
        max_ep_str = str(max_ep) if max_ep is not None else "n/a"
        lines.append(
            "Epochs: "
            f"conversations={summary.get('active_conversations', 0)} "
            f"(active>0: {summary.get('conversations_with_active_epoch', 0)}, max_epoch={max_ep_str}) | "
            f"codex_resets={summary.get('total_codex_resets', 0)} | "
            f"compact_epochs={summary.get('compact_epoch_entries', 0)} | "
            f"ledger_compactions={summary.get('ledger_compaction_events', 0)}"
        )

    last_cmp = summary.get("last_compaction_at")
    last_src = summary.get("last_compaction_source")
    if last_cmp:
        lines.append(f"Last compaction: {last_cmp} (source: {last_src or 'unknown'})")
    else:
        lines.append("Last compaction: none recorded")

    lines.append(
        "Savings: "
        f"codex_chain={savings.get('codex_chain_tokens_saved_est', 0):,} est tokens | "
        f"compact_epochs={savings.get('compact_epochs_chars_saved', 0):,} chars | "
        f"ledger={savings.get('ledger_chars_saved', 0):,} chars "
        f"(~{savings.get('ledger_est_tokens_saved', 0):,} tokens)"
    )

    if frozen.get("present"):
        lines.append(
            "Frozen prefixes: "
            f"status={frozen.get('status', 'unknown')} | "
            f"entries={frozen.get('entry_count', 0)} | "
            f"max_boundary={frozen.get('max_boundary', 0)} | "
            f"saved={frozen.get('total_saved_chars', 0):,} chars "
            f"(~{frozen.get('est_tokens_saved', 0):,} tokens) | "
            f"hits={frozen.get('ledger_frozen_hits', 0)}"
        )
    else:
        lines.append(f"Frozen prefixes: none (hits={frozen.get('ledger_frozen_hits', 0)})")

    if convs:
        lines.append("")
        lines.append("Conversations:")
        for c in convs:
            cid = _short_id(str(c.get("conversation_id") or "-"))
            ep = c.get("active_epoch")
            ep_s = str(ep) if ep is not None else "n/a"
            rst = c.get("reset_count")
            rst_s = str(rst) if rst is not None else "n/a"
            tok = c.get("tokens_saved_est")
            tok_s = f"{tok:,} tok" if tok is not None else "n/a"
            mdl = str(c.get("model") or "-")
            lcmp = c.get("last_compaction_at") or c.get("last_activity_at") or "-"
            extra = " [pending_summary]" if c.get("has_pending_summary") else ""
            lines.append(
                f"  - {cid}: epoch={ep_s}, resets={rst_s}, saved={tok_s}, model={mdl}, last={lcmp}{extra}"
            )
        if report.get("conversations_truncated"):
            total_c = report.get("conversations_total", len(convs))
            lines.append(f"  ... showing {len(convs)} of {total_c} conversations (use --limit to adjust)")

    if issues:
        lines.append("")
        lines.append("Issues:")
        for issue in issues:
            lines.append(f"  ! {issue}")

    return "\n".join(lines)
