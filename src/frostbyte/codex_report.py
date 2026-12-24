"""Read-only report of persisted Codex chain state in FrostByte's MITM data directory."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import time
from typing import Any

from .codex_chain_compactor import CHAIN_STATE_FILENAME
from .state_store import resolve_mitm_dir

DEFAULT_LIMIT = 20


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
        return "unknown"
    sec = max(0.0, float(seconds))
    if sec < 60:
        return f"{int(round(sec))}s"
    if sec < 3600:
        return f"{sec / 60.0:.1f}m"
    if sec < 86400:
        return f"{sec / 3600.0:.1f}h"
    return f"{sec / 86400.0:.1f}d"


def _reject_non_finite(constant: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {constant}")


def _safe_nonneg_int(raw: Any) -> tuple[int | None, bool]:
    """Return ``(value_or_none, schema_ok)`` for an optional non-negative int field."""
    if raw is None:
        return None, True
    if isinstance(raw, bool):
        return None, False
    if isinstance(raw, int):
        if raw >= 0:
            return raw, True
        return None, False
    if isinstance(raw, float):
        if math.isfinite(raw) and raw >= 0 and raw.is_integer():
            return int(raw), True
        return None, False
    return None, False


def _safe_timestamp(raw: Any) -> tuple[float | None, str | None, bool]:
    """Return ``(ts_or_none, iso_or_none, schema_ok)`` for an epoch timestamp field."""
    if raw is None:
        return None, None, True
    if isinstance(raw, bool):
        return None, None, False
    if not isinstance(raw, (int, float)):
        return None, None, False
    val = float(raw)
    if not math.isfinite(val):
        return None, None, False
    if val == 0.0:
        # CodexChainState defaults last_response_wall to 0.0 when no response yet.
        return None, None, True
    if val < 0:
        return None, None, False
    iso = _utc_iso(val)
    if iso is None:
        return None, None, False
    return val, iso, True


def _safe_stat_bytes(path: Path) -> tuple[bool, int | None, float | None, str | None]:
    """Return ``(exists, size_bytes, mtime_ts, stat_error)`` without modifying disk."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return False, 0, None, None
    except OSError as exc:
        return True, None, None, f"{type(exc).__name__}: {exc}"
    return True, int(st.st_size), float(st.st_mtime), None


def _parse_chain_entry(
    raw_key: Any,
    val: Any,
    *,
    now_ts: float,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Parse one ``CodexChainState`` dict entry; returns ``(chain_record, invalid_record)``."""
    if not isinstance(raw_key, str) or not raw_key.strip() or not isinstance(val, dict):
        return None, {
            "conversation_id": str(raw_key) if raw_key is not None else "<null>",
            "error": f"expected non-empty string key and object value, got {type(val).__name__}",
        }

    key_clean = raw_key.strip()
    warnings: list[str] = []

    raw_pin = val.get("session_pin_key")
    if raw_pin is None:
        conv_id = key_clean
    elif isinstance(raw_pin, str) and raw_pin.strip():
        conv_id = raw_pin.strip()
    elif isinstance(raw_pin, str):
        conv_id = key_clean
    else:
        warnings.append(f"invalid session_pin_key type ({type(raw_pin).__name__})")
        conv_id = key_clean

    raw_transcript = val.get("transcript")
    if isinstance(raw_transcript, list):
        transcript_items: int | None = len(raw_transcript)
    else:
        transcript_items = None
        if raw_transcript is None:
            warnings.append("missing transcript")
        else:
            warnings.append(f"invalid transcript type ({type(raw_transcript).__name__})")

    raw_leading = val.get("leading_context_items")
    if raw_leading is None:
        leading_items: int | None = None
    elif isinstance(raw_leading, list):
        leading_items = len(raw_leading)
    else:
        leading_items = None
        warnings.append(f"invalid leading_context_items type ({type(raw_leading).__name__})")

    active_epoch, epoch_ok = _safe_nonneg_int(val.get("active_epoch"))
    if not epoch_ok:
        warnings.append("invalid active_epoch")

    delta_turns, delta_ok = _safe_nonneg_int(val.get("delta_turns"))
    if not delta_ok:
        warnings.append("invalid delta_turns")

    last_prompt_tokens, pt_ok = _safe_nonneg_int(val.get("last_prompt_tokens"))
    if not pt_ok:
        warnings.append("invalid last_prompt_tokens")

    reset_count, reset_ok = _safe_nonneg_int(val.get("reset_count"))
    if not reset_ok:
        warnings.append("invalid reset_count")

    tokens_saved_est, saved_ok = _safe_nonneg_int(val.get("total_tokens_saved_est"))
    if not saved_ok:
        warnings.append("invalid total_tokens_saved_est")

    raw_model = val.get("model")
    if raw_model is None:
        model_str: str | None = None
    elif isinstance(raw_model, str):
        model_str = raw_model.strip() or None
    else:
        model_str = None
        warnings.append(f"invalid model type ({type(raw_model).__name__})")

    raw_resp_id = val.get("last_response_id")
    if raw_resp_id is None:
        last_response_id: str | None = None
    elif isinstance(raw_resp_id, str):
        last_response_id = raw_resp_id.strip() or None
    else:
        last_response_id = None
        warnings.append(f"invalid last_response_id type ({type(raw_resp_id).__name__})")

    raw_prior = val.get("prior_summary")
    if raw_prior is None:
        has_prior_summary = False
    elif isinstance(raw_prior, str):
        has_prior_summary = bool(raw_prior.strip())
    else:
        has_prior_summary = False
        warnings.append(f"invalid prior_summary type ({type(raw_prior).__name__})")

    touch_ts, touch_iso, touch_ok = _safe_timestamp(val.get("last_touched"))
    if not touch_ok:
        warnings.append("invalid last_touched")

    wall_ts, wall_iso, wall_ok = _safe_timestamp(val.get("last_response_wall"))
    if not wall_ok:
        warnings.append("invalid last_response_wall")

    raw_pending = val.get("pending_summary")
    has_pending_summary = False
    pending_model: str | None = None
    pending_upto_idx: int | None = None
    pending_tokens: int | None = None
    pending_ts: float | None = None
    pending_iso: str | None = None
    if raw_pending is not None:
        if isinstance(raw_pending, dict):
            has_pending_summary = True
            pm = raw_pending.get("model")
            if isinstance(pm, str):
                pending_model = pm.strip() or None
            elif pm is not None:
                warnings.append(f"invalid pending_summary.model type ({type(pm).__name__})")
            pending_upto_idx, pu_ok = _safe_nonneg_int(raw_pending.get("upto_idx"))
            if not pu_ok:
                warnings.append("invalid pending_summary.upto_idx")
            pending_tokens, ptok_ok = _safe_nonneg_int(raw_pending.get("tokens"))
            if not ptok_ok:
                warnings.append("invalid pending_summary.tokens")
            pending_ts, pending_iso, pts_ok = _safe_timestamp(raw_pending.get("generated_at"))
            if not pts_ok:
                warnings.append("invalid pending_summary.generated_at")
        else:
            warnings.append(f"invalid pending_summary type ({type(raw_pending).__name__})")

    # Last checkpoint: latest valid timestamp across response wall, touch, or prewarm summary.
    checkpoint_candidates: list[tuple[float, str, str | None]] = []
    if wall_ts is not None:
        checkpoint_candidates.append((wall_ts, "last_response_wall", wall_iso))
    if touch_ts is not None:
        checkpoint_candidates.append((touch_ts, "last_touched", touch_iso))
    if pending_ts is not None:
        checkpoint_candidates.append((pending_ts, "pending_summary.generated_at", pending_iso))

    last_cp_ts: float | None = None
    last_cp_source: str | None = None
    last_cp_iso: str | None = None
    if checkpoint_candidates:
        priority = {"last_response_wall": 2, "last_touched": 1, "pending_summary.generated_at": 0}
        last_cp_ts, last_cp_source, last_cp_iso = max(
            checkpoint_candidates,
            key=lambda item: (item[0], priority.get(item[1], -1)),
        )

    age_seconds = max(0.0, now_ts - last_cp_ts) if last_cp_ts is not None else None
    age_text = _format_age(age_seconds)

    record = {
        "conversation_id": conv_id,
        "state_key": key_clean,
        "model": model_str,
        "active_epoch": active_epoch,
        "transcript_items": transcript_items,
        "leading_context_items": leading_items,
        "delta_turns": delta_turns,
        "last_prompt_tokens": last_prompt_tokens,
        "reset_count": reset_count,
        "tokens_saved_est": tokens_saved_est,
        "last_response_id": last_response_id,
        "has_prior_summary": has_prior_summary,
        "has_pending_summary": has_pending_summary,
        "pending_summary_model": pending_model,
        "pending_summary_upto_idx": pending_upto_idx,
        "pending_summary_tokens": pending_tokens,
        "pending_summary_at": pending_iso,
        "last_response_at": wall_iso,
        "last_touched_at": touch_iso,
        "last_checkpoint_ts": last_cp_ts,
        "last_checkpoint_at": last_cp_iso,
        "last_checkpoint_source": last_cp_source,
        "last_checkpoint_age_seconds": round(age_seconds, 3) if age_seconds is not None else None,
        "last_checkpoint_age": age_text,
        "schema_ok": len(warnings) == 0,
        "schema_warnings": warnings,
    }
    return record, None


def build_codex_report(
    mitm_dir: Path | str | None = None,
    *,
    data_dir: Path | str | None = None,
    conversation: str | None = None,
    limit: int = DEFAULT_LIMIT,
    now: float | None = None,
) -> dict[str, Any]:
    """Inspect persisted ``codex_chain_state.json`` in pure read-only mode."""
    base_mitm_dir = resolve_mitm_dir_readonly(mitm_dir, data_dir=data_dir)
    state_path = base_mitm_dir / CHAIN_STATE_FILENAME
    tmp_path = state_path.with_suffix(".tmp")
    now_ts = float(time.time() if now is None else now)
    limit_val = max(1, int(limit))

    conv_filter = conversation.strip() if isinstance(conversation, str) and conversation.strip() else None
    mode = "conversation" if conv_filter is not None else "summary"

    mitm_dir_exists = base_mitm_dir.is_dir()
    state_present, state_bytes, state_mtime_ts, state_stat_err = _safe_stat_bytes(state_path)
    tmp_present, tmp_bytes, tmp_mtime_ts, tmp_stat_err = _safe_stat_bytes(tmp_path)

    total_disk_bytes: int | None
    if state_bytes is None and tmp_bytes is None:
        total_disk_bytes = None
    else:
        total_disk_bytes = int(state_bytes or 0) + int(tmp_bytes or 0)

    warnings: list[str] = []
    if state_stat_err:
        warnings.append(f"state_file_stat_error: {state_stat_err}")
    if tmp_stat_err:
        warnings.append(f"tmp_file_stat_error: {tmp_stat_err}")
    if tmp_present:
        warnings.append(
            f"concurrent_write_in_progress: {tmp_path.name} exists ({tmp_bytes if tmp_bytes is not None else 'unknown'}B)"
        )

    status = "missing"
    error: str | None = None
    chains: list[dict[str, Any]] = []
    invalid_entries: list[dict[str, Any]] = []

    if state_present:
        try:
            raw_text = state_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            status = "unreadable"
            error = f"{type(exc).__name__}: {exc}"
        else:
            if not raw_text.strip():
                status = "corrupt"
                error = "empty or whitespace-only JSON file"
            else:
                try:
                    parsed = json.loads(raw_text, parse_constant=_reject_non_finite)
                except (json.JSONDecodeError, ValueError) as exc:
                    status = "corrupt"
                    error = f"{type(exc).__name__}: {exc}"
                else:
                    if not isinstance(parsed, dict):
                        status = "invalid_schema"
                        error = f"expected top-level JSON object, got {type(parsed).__name__}"
                    elif len(parsed) == 0:
                        status = "empty"
                    else:
                        for raw_key, raw_val in parsed.items():
                            rec, inv = _parse_chain_entry(raw_key, raw_val, now_ts=now_ts)
                            if rec is not None:
                                chains.append(rec)
                            if inv is not None:
                                invalid_entries.append(inv)
                        if not chains and invalid_entries:
                            status = "invalid_schema"
                            error = f"all {len(invalid_entries)} entry(s) failed schema validation"
                        else:
                            status = "ok"

    chains.sort(
        key=lambda c: (
            -(float(c["last_checkpoint_ts"]) if c.get("last_checkpoint_ts") is not None else -1.0),
            str(c.get("conversation_id") or ""),
        )
    )

    if mode == "conversation":
        matched = [
            c
            for c in chains
            if c.get("conversation_id") == conv_filter or c.get("state_key") == conv_filter
        ]
        found = len(matched) > 0
        scoped_chains = matched
    else:
        found = None
        scoped_chains = chains

    schema_warning_chains = sum(1 for c in scoped_chains if not c.get("schema_ok", True))

    model_counts: dict[str, int] = {}
    for c in scoped_chains:
        m = c.get("model")
        if isinstance(m, str) and m:
            model_counts[m] = model_counts.get(m, 0) + 1

    known_transcripts = [c["transcript_items"] for c in scoped_chains if c.get("transcript_items") is not None]
    total_transcript_items: int | None
    if not scoped_chains:
        total_transcript_items = 0 if status in {"missing", "empty", "ok"} else None
    elif known_transcripts:
        total_transcript_items = sum(int(x) for x in known_transcripts)
    else:
        total_transcript_items = None

    known_deltas = [c["delta_turns"] for c in scoped_chains if c.get("delta_turns") is not None]
    total_delta_turns = (
        sum(int(x) for x in known_deltas)
        if known_deltas
        else (0 if not scoped_chains and status in {"missing", "empty", "ok"} else None)
    )

    known_resets = [c["reset_count"] for c in scoped_chains if c.get("reset_count") is not None]
    total_resets = (
        sum(int(x) for x in known_resets)
        if known_resets
        else (0 if not scoped_chains and status in {"missing", "empty", "ok"} else None)
    )

    known_saved = [c["tokens_saved_est"] for c in scoped_chains if c.get("tokens_saved_est") is not None]
    total_tokens_saved = (
        sum(int(x) for x in known_saved)
        if known_saved
        else (0 if not scoped_chains and status in {"missing", "empty", "ok"} else None)
    )

    known_epochs = [int(c["active_epoch"]) for c in scoped_chains if c.get("active_epoch") is not None]
    max_active_epoch = max(known_epochs) if known_epochs else None

    latest_cp_ts: float | None = None
    latest_cp_iso: str | None = None
    for c in scoped_chains:
        ts = c.get("last_checkpoint_ts")
        if ts is not None and (latest_cp_ts is None or float(ts) > latest_cp_ts):
            latest_cp_ts = float(ts)
            latest_cp_iso = c.get("last_checkpoint_at")

    latest_age_sec = max(0.0, now_ts - latest_cp_ts) if latest_cp_ts is not None else None

    has_issues = (
        status in {"corrupt", "invalid_schema", "unreadable"}
        or len(invalid_entries) > 0
        or schema_warning_chains > 0
        or tmp_present
        or bool(state_stat_err)
        or (mode == "conversation" and not found)
    )
    exit_code = 1 if has_issues else 0

    returned_chains = scoped_chains[:limit_val] if mode == "summary" else scoped_chains

    return {
        "schema_version": 1,
        "generated_at": _utc_iso(now_ts),
        "mode": mode,
        "requested_conversation": conv_filter,
        "found": found,
        "mitm_dir": str(base_mitm_dir),
        "mitm_dir_exists": mitm_dir_exists,
        "state_file": str(state_path),
        "status": status,
        "error": error,
        "warnings": warnings,
        "disk_usage": {
            "state_file_present": state_present,
            "state_file_bytes": state_bytes,
            "state_file_mtime": _utc_iso(state_mtime_ts),
            "tmp_file_present": tmp_present,
            "tmp_file_bytes": tmp_bytes,
            "tmp_file_mtime": _utc_iso(tmp_mtime_ts),
            "total_bytes": total_disk_bytes,
        },
        "summary": {
            "total_chains": len(scoped_chains),
            "returned_chains": len(returned_chains),
            "invalid_entries": len(invalid_entries),
            "schema_warning_chains": schema_warning_chains,
            "models": sorted(model_counts.keys()),
            "model_counts": model_counts,
            "total_transcript_items": total_transcript_items,
            "total_delta_turns": total_delta_turns,
            "total_resets": total_resets,
            "total_tokens_saved_est": total_tokens_saved,
            "max_active_epoch": max_active_epoch,
            "latest_checkpoint_at": latest_cp_iso,
            "latest_checkpoint_age_seconds": round(latest_age_sec, 3) if latest_age_sec is not None else None,
            "latest_checkpoint_age": _format_age(latest_age_sec),
        },
        "limit": limit_val,
        "chains": returned_chains,
        "invalid_entries": invalid_entries[:limit_val],
        "exit_code": exit_code,
    }


def build_codex_rollout_report(
    rollout: Path, usage_path: Path, *, limit: int = DEFAULT_LIMIT
) -> dict[str, Any]:
    """Attribute proxy telemetry to Codex turns by provider response ID."""
    by_response: dict[str, tuple[dict[str, Any], tuple[int, int]]] = {}
    turns: dict[tuple[str, str], dict[str, Any]] = {}
    ambiguous_rollout: set[str] = set()
    invalid_rollout_rows = 0
    errors: list[str] = []

    try:
        with rollout.open(encoding="utf-8") as source:
            for line in source:
                try:
                    record = json.loads(line, parse_constant=_reject_non_finite)
                except ValueError:
                    invalid_rollout_rows += 1
                    continue
                if not isinstance(record, dict) or record.get("type") != "token_usage_record":
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    invalid_rollout_rows += 1
                    continue
                thread_id, turn_id, response_id = (
                    payload.get(key) for key in ("thread_id", "turn_id", "response_id")
                )
                usage = payload.get("usage")
                if not all(isinstance(key, str) and key for key in (thread_id, turn_id, response_id)) or not isinstance(usage, dict):
                    invalid_rollout_rows += 1
                    continue
                input_tokens, _ = _safe_nonneg_int(usage.get("input_tokens"))
                cached_tokens, _ = _safe_nonneg_int(usage.get("cached_input_tokens"))
                if input_tokens is None or cached_tokens is None or cached_tokens > input_tokens:
                    invalid_rollout_rows += 1
                    continue
                scope = (thread_id, turn_id)
                counts = (input_tokens, cached_tokens)
                if response_id in by_response:
                    previous_turn, previous_counts = by_response[response_id]
                    if previous_turn is not turns.get(scope) or previous_counts != counts:
                        ambiguous_rollout.add(response_id)
                    continue
                turn = turns.setdefault(scope, {
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "responses": 0,
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "matched_responses": 0,
                    "ambiguous_responses": 0,
                    "matched_input_tokens": 0,
                    "matched_cached_input_tokens": 0,
                    "token_count_mismatches": 0,
                    "wire_rewritten_responses": 0,
                    "matched_byte_pairs": 0,
                    "matched_request_bytes": 0,
                    "matched_wire_request_bytes": 0,
                })
                by_response[response_id] = (turn, counts)
    except (OSError, UnicodeError) as exc:
        errors.append(f"Rollout unreadable ({type(exc).__name__})")

    proxy_rows: dict[str, dict[str, Any]] = {}
    ambiguous_proxy: set[str] = set()
    invalid_proxy_rows = 0
    try:
        with usage_path.open(encoding="utf-8") as source:
            for line in source:
                try:
                    row = json.loads(line, parse_constant=_reject_non_finite)
                except ValueError:
                    invalid_proxy_rows += 1
                    continue
                response_id = row.get("codex_response_id") if isinstance(row, dict) else None
                if not isinstance(response_id, str) or response_id not in by_response:
                    continue
                if response_id in proxy_rows:
                    ambiguous_proxy.add(response_id)
                else:
                    proxy_rows[response_id] = row
    except (OSError, UnicodeError) as exc:
        errors.append(f"Proxy usage unreadable ({type(exc).__name__})")

    for response_id, (turn, (input_tokens, cached_tokens)) in by_response.items():
        if response_id in ambiguous_rollout:
            turn["ambiguous_responses"] += 1
            continue
        turn["responses"] += 1
        turn["input_tokens"] += input_tokens
        turn["cached_input_tokens"] += cached_tokens
        if response_id in ambiguous_proxy:
            turn["ambiguous_responses"] += 1
            continue
        proxy = proxy_rows.get(response_id)
        if proxy is None:
            continue
        turn["matched_responses"] += 1
        turn["matched_input_tokens"] += input_tokens
        turn["matched_cached_input_tokens"] += cached_tokens
        if proxy.get("wire_rewritten") is True:
            turn["wire_rewritten_responses"] += 1
        req_bytes, _ = _safe_nonneg_int(proxy.get("req_bytes"))
        wire_req_bytes, _ = _safe_nonneg_int(proxy.get("wire_req_bytes"))
        if req_bytes is not None and wire_req_bytes is not None:
            turn["matched_byte_pairs"] += 1
            turn["matched_request_bytes"] += req_bytes
            turn["matched_wire_request_bytes"] += wire_req_bytes
        proxy_counts = tuple(_safe_nonneg_int(proxy.get(key))[0] for key in ("prompt_tokens", "cached_tokens"))
        if proxy_counts != (input_tokens, cached_tokens):
            turn["token_count_mismatches"] += 1

    totals = {
        key: sum(turn[key] for turn in turns.values())
        for key in (
            "responses", "input_tokens", "cached_input_tokens", "matched_responses",
            "ambiguous_responses", "matched_input_tokens", "matched_cached_input_tokens",
            "token_count_mismatches", "wire_rewritten_responses", "matched_byte_pairs",
            "matched_request_bytes", "matched_wire_request_bytes",
        )
    }
    return {
        "mode": "rollout",
        "totals": totals,
        "turn_count": len(turns),
        "turns": list(turns.values())[-limit:],
        "invalid_rollout_rows": invalid_rollout_rows,
        "invalid_proxy_rows": invalid_proxy_rows,
        "errors": errors,
        "exit_code": int(bool(errors)),
    }


def _fmt_val(val: Any) -> str:
    return "unknown" if val is None else str(val)


def format_codex_report(report: dict[str, Any]) -> str:
    """Format a Codex chain state or rollout report into concise text."""
    if report.get("mode") == "rollout":
        totals = report["totals"]
        lines = [
            "FrostByte Codex Rollout Usage",
            f"Model-reported tokens: input={totals['input_tokens']} cached={totals['cached_input_tokens']}",
            (
                f"Proxy matches by response ID: {totals['matched_responses']}/{totals['responses']} "
                f"(ambiguous={totals['ambiguous_responses']}, "
                f"wire_rewrites={totals['wire_rewritten_responses']}, "
                f"token_count_mismatches={totals['token_count_mismatches']})"
            ),
        ]
        if totals["matched_byte_pairs"]:
            lines.append(
                f"Proxy request bytes ({totals['matched_byte_pairs']} pairs): "
                f"original={totals['matched_request_bytes']} wire={totals['matched_wire_request_bytes']}"
            )
        for turn in report["turns"]:
            lines.append(
                f"- Turn {turn['turn_id']}: input={turn['input_tokens']} "
                f"cached={turn['cached_input_tokens']} "
                f"proxy_matches={turn['matched_responses']}/{turn['responses']}"
            )
        if report["invalid_rollout_rows"] or report["invalid_proxy_rows"]:
            lines.append(
                f"Invalid rows: rollout={report['invalid_rollout_rows']} proxy={report['invalid_proxy_rows']}"
            )
        return "\n".join([*lines, *report["errors"]])

    disk = report.get("disk_usage") or {}
    summary = report.get("summary") or {}
    status = str(report.get("status") or "unknown")
    total_bytes = disk.get("total_bytes")
    bytes_label = f"{total_bytes}B" if total_bytes is not None else "unknown"

    lines: list[str] = [
        f"FrostByte Codex Chain Report ({report.get('state_file', '')})",
        (
            f"Status: {status} | Disk: {bytes_label} "
            f"(state={_fmt_val(disk.get('state_file_bytes'))}B, "
            f"tmp={_fmt_val(disk.get('tmp_file_bytes'))}B)"
        ),
    ]

    if report.get("error"):
        lines.append(f"Error: {report['error']}")
    for w in report.get("warnings") or []:
        lines.append(f"Warning: {w}")

    mode = report.get("mode")
    if mode == "conversation":
        conv_id = report.get("requested_conversation")
        if not report.get("found"):
            lines.append(f"Conversation '{conv_id}' not found (status={status}).")
            return "\n".join(lines)

    models = summary.get("models") or []
    models_str = ", ".join(models) if models else "none"
    lines.append(
        f"Summary: chains={_fmt_val(summary.get('total_chains'))}, "
        f"transcript_items={_fmt_val(summary.get('total_transcript_items'))}, "
        f"delta_turns={_fmt_val(summary.get('total_delta_turns'))}, "
        f"resets={_fmt_val(summary.get('total_resets'))}, "
        f"max_epoch={_fmt_val(summary.get('max_active_epoch'))} | "
        f"Models: {models_str} | "
        f"Last checkpoint: {summary.get('latest_checkpoint_at') or 'unknown'} "
        f"(age={summary.get('latest_checkpoint_age') or 'unknown'})"
    )

    chains = report.get("chains") or []
    if not chains:
        if status in {"missing", "empty"} and not (report.get("invalid_entries") or []):
            lines.append("No Codex chains recorded yet.")
    else:
        for c in chains:
            warn_tag = " [SCHEMA_WARN]" if not c.get("schema_ok", True) else ""
            lines.append(
                f"- {c.get('conversation_id')}{warn_tag}: "
                f"model={c.get('model') or 'unknown'} | "
                f"items={_fmt_val(c.get('transcript_items'))}, "
                f"delta_turns={_fmt_val(c.get('delta_turns'))}, "
                f"epoch={_fmt_val(c.get('active_epoch'))}, "
                f"resets={_fmt_val(c.get('reset_count'))} | "
                f"checkpoint={c.get('last_checkpoint_at') or 'unknown'} "
                f"(age={c.get('last_checkpoint_age') or 'unknown'})"
            )
            if c.get("schema_warnings"):
                lines.append(f"  warnings: {', '.join(c['schema_warnings'])}")

    total_chains = int(summary.get("total_chains") or 0)
    returned_chains = int(summary.get("returned_chains") or len(chains))
    if mode == "summary" and total_chains > returned_chains:
        lines.append(f"... showing {returned_chains} of {total_chains} chains (use --limit to view more)")

    for inv in report.get("invalid_entries") or []:
        lines.append(f"- [INVALID] {inv.get('conversation_id')}: {inv.get('error')}")

    return "\n".join(lines)
