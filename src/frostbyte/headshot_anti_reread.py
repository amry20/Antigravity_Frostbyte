"""Active-context Head-Shot anti-re-read guard and reuse contract.

Tracks disk-verified, complete, verbatim slices delivered in a session's active
Head-Shot context (keyed strictly by ``sid``, validated by live SHA-256 content
identity and compaction epoch) so duplicate disk reads are intercepted before
re-reading unchanged evidence — both in PreToolUse (all read tools) and inside
``fb_read_slices`` (reuse / partial-overlap narrowing).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any, Mapping, Sequence

from . import cbm_index
from .edit_guards import _file_sig, _merge_ranges, _norm_key, is_valid_file_sig
from .collab_blackboard import file_flock

_EVIDENCE_FILENAME = "headshot_delivered_evidence.json"
_EVIDENCE_LOCK = "headshot_delivered_evidence.lock"
_HANDOFF_FILENAME = "headshot_read_handoff.json"
_HANDOFF_LOCK = "headshot_read_handoff.lock"
_TOOL_WS_HANDOFF_FILENAME = "mcp_tool_workspace_handoff.json"
_TOOL_WS_HANDOFF_LOCK = "mcp_tool_workspace_handoff.lock"
_DEFAULT_TTL_SEC = 1800.0
_HANDOFF_TTL_SEC = 15.0
_MAX_SESSIONS = 64

_USER_REREAD_RE = re.compile(
    r"(?:"
    r"\bbaca\s+ulang\b|\bbaca\s+lagi\b|\bcek\s+ulang\s+(?:isi|file|baris|kode)\b|"
    r"\bperiksa\s+ulang\s+(?:isi|file|baris|kode)\b|"
    r"\bre-?read\b|\bread\s+(?:it\s+|the\s+file\s+|this\s+)?again\b|"
    r"\bfresh\s+read\b|\bverify\s+fresh\s+from\s+disk\b|\bread\s+fresh\s+from\s+disk\b"
    r")",
    re.IGNORECASE,
)

_NATIVE_READ_TOOLS = frozenset({"view_file", "read_file", "open_file", "sqz_read_file"})
_SYMBOL_READ_TOOLS = frozenset({"get_code_snippet", "view_code_item"})
_SLICE_READ_TOOLS = frozenset({"fb_read_slices", "ctx_read_slices"})
ALL_ANTI_REREAD_TOOLS = _NATIVE_READ_TOOLS | _SYMBOL_READ_TOOLS | _SLICE_READ_TOOLS
MCP_WORKSPACE_HANDOFF_TOOLS = frozenset(
    {
        "fb_batch_search",
        "ctx_batch_search",
        "fb_map",
        "fb_refs",
        "fb_impact",
        "fb_doc_drift",
        "fb_preflight_edits",
        "fb_apply_edits",
        "fb_diagnose",
    }
)


def detect_user_reread_request(prompt: str) -> bool:
    """Return True when the user's prompt explicitly asks to re-read files from disk."""
    txt = str(prompt or "").strip()
    if not txt:
        return False
    return bool(_USER_REREAD_RE.search(txt))


def _resolve_data_dir(data_dir: Path | str | None = None) -> Path:
    return cbm_index.resolve_cbm_index_data_dir(data_dir)


def _resolve_cache_dir(data_dir: Path | str | None = None) -> Path:
    ddir = _resolve_data_dir(data_dir)
    return ddir / "cache"


def _get_sid_compact_epoch(sid: str, data_dir: Path | str | None = None) -> float:
    try:
        from .hook import get_compaction_epoch_for_sid

        return float(get_compaction_epoch_for_sid(_resolve_cache_dir(data_dir), sid=sid) or 0.0)
    except Exception:
        return 0.0


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_json_dict(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def subtract_ranges(
    requested: tuple[int, int],
    covered: Sequence[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Return sorted uncovered sub-intervals of ``requested`` not in ``covered``."""
    rs, re_ln = int(requested[0]), int(requested[1])
    if rs <= 0 or re_ln < rs:
        return []
    merged = _merge_ranges([(int(a), int(b)) for a, b in covered if a > 0 and b >= a])
    if not merged:
        return [(rs, re_ln)]
    uncovered: list[tuple[int, int]] = []
    cur = rs
    for cs, ce in merged:
        if ce < cur:
            continue
        if cs > re_ln:
            break
        if cs > cur:
            uncovered.append((cur, min(re_ln, cs - 1)))
        cur = max(cur, ce + 1)
        if cur > re_ln:
            break
    if cur <= re_ln:
        uncovered.append((cur, re_ln))
    return uncovered


def _canonical_read_slices_fp(args: Mapping[str, Any] | None) -> str:
    if not isinstance(args, Mapping):
        return ""
    reqs = args.get("requests")
    if not isinstance(reqs, Sequence) or isinstance(reqs, (str, bytes)):
        return ""
    norm_reqs: list[dict[str, Any]] = []
    for item in reqs[:25]:
        if not isinstance(item, Mapping):
            continue
        norm_item: dict[str, Any] = {}
        for k in sorted(item.keys()):
            v = item.get(k)
            if v is not None:
                norm_item[str(k)] = v
        if norm_item:
            norm_reqs.append(norm_item)
    if not norm_reqs:
        return ""
    payload: dict[str, Any] = {"requests": norm_reqs}
    if args.get("max_bytes") is not None:
        payload["max_bytes"] = args.get("max_bytes")
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


def _normalize_handoff_state(raw: Any, now: float) -> dict[str, Any]:
    """Return pruned v2 handoff state ``{"v": 2, "by_token": ..., "by_fp": ...}``."""
    by_token: dict[str, dict[str, Any]] = {}
    by_fp: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return {"v": 2, "by_token": by_token, "by_fp": by_fp}

    if raw.get("v") == 2 and isinstance(raw.get("by_fp"), dict):
        raw_tokens = raw.get("by_token") if isinstance(raw.get("by_token"), dict) else {}
        for tok, rec in raw_tokens.items():
            if not isinstance(rec, dict):
                continue
            ts = float(rec.get("ts") or 0.0)
            if (now - ts) <= _HANDOFF_TTL_SEC and str(rec.get("sid") or "").strip():
                by_token[str(tok)] = {
                    "sid": str(rec.get("sid") or "").strip(),
                    "workspace": str(rec.get("workspace") or "").strip(),
                    "fp": str(rec.get("fp") or "").strip(),
                    "ts": ts,
                }
        for fp, bucket in raw["by_fp"].items():
            if not isinstance(bucket, dict):
                continue
            entries: list[dict[str, Any]] = []
            for ent in bucket.get("entries") or []:
                if not isinstance(ent, dict):
                    continue
                ts = float(ent.get("ts") or 0.0)
                sid_v = str(ent.get("sid") or "").strip()
                if sid_v and (now - ts) <= _HANDOFF_TTL_SEC:
                    entries.append(
                        {
                            "id": str(ent.get("id") or ""),
                            "sid": sid_v,
                            "workspace": str(ent.get("workspace") or "").strip(),
                            "ts": ts,
                        }
                    )
            amb_ts = float(bucket.get("ambiguous_ts") or 0.0)
            amb_rem = max(0, int(bucket.get("ambiguous_remaining") or 0))
            amb_active = bool(bucket.get("ambiguous")) and amb_rem > 0 and (now - amb_ts) <= _HANDOFF_TTL_SEC
            amb_sids = (
                sorted({str(s).strip() for s in (bucket.get("ambiguous_sids") or []) if str(s).strip()})
                if amb_active
                else []
            )
            amb_ws = (
                sorted({str(w).strip() for w in (bucket.get("ambiguous_workspaces") or []) if str(w).strip()})
                if amb_active
                else []
            )
            if entries or amb_active:
                by_fp[str(fp)] = {
                    "entries": entries[-32:],
                    "ambiguous": amb_active,
                    "ambiguous_sids": amb_sids,
                    "ambiguous_workspaces": amb_ws,
                    "ambiguous_remaining": amb_rem if amb_active else 0,
                    "ambiguous_ts": amb_ts if amb_active else 0.0,
                }
        return {"v": 2, "by_token": by_token, "by_fp": by_fp}

    # Legacy v1 flat {fp: {sid, workspace, ts}} migration
    for fp, rec in raw.items():
        if not isinstance(rec, dict):
            continue
        ts = float(rec.get("ts") or 0.0)
        sid_v = str(rec.get("sid") or "").strip()
        if sid_v and (now - ts) <= _HANDOFF_TTL_SEC:
            by_fp[str(fp)] = {
                "entries": [{"id": "", "sid": sid_v, "workspace": str(rec.get("workspace") or "").strip(), "ts": ts}],
                "ambiguous": False,
                "ambiguous_sids": [],
                "ambiguous_remaining": 0,
                "ambiguous_ts": 0.0,
            }
    return {"v": 2, "by_token": by_token, "by_fp": by_fp}


def record_mcp_read_handoff(
    *,
    args: Mapping[str, Any] | None,
    sid: str,
    workspace: Path | str | None = None,
    call_id: str = "",
    data_dir: Path | str | None = None,
) -> str:
    """Bind an in-flight ``fb_read_slices`` call to ``sid`` (with call_id correlation and cross-session ambiguity detection)."""
    sid_s = str(sid or "").strip()
    ws_s = str(workspace or "").strip()
    call_id_s = str(call_id or "").strip()
    fp = _canonical_read_slices_fp(args)
    if not sid_s or not fp:
        return ""
    try:
        ddir = _resolve_data_dir(data_dir)
        path = ddir / _HANDOFF_FILENAME
        lock = ddir / _HANDOFF_LOCK
        now = time.time()
        with file_flock(lock, timeout_sec=0.5):
            state = _normalize_handoff_state(_load_json_dict(path), now)
            by_token: dict[str, dict[str, Any]] = state["by_token"]
            by_fp: dict[str, dict[str, Any]] = state["by_fp"]
            if call_id_s:
                by_token[call_id_s] = {
                    "sid": sid_s,
                    "workspace": ws_s,
                    "fp": fp,
                    "ts": now,
                }
            bucket = by_fp.get(fp) or {
                "entries": [],
                "ambiguous": False,
                "ambiguous_sids": [],
                "ambiguous_remaining": 0,
                "ambiguous_ts": 0.0,
            }
            entries: list[dict[str, Any]] = list(bucket.get("entries") or [])
            still_amb = bool(bucket.get("ambiguous")) and int(bucket.get("ambiguous_remaining") or 0) > 0
            prev_rem = int(bucket.get("ambiguous_remaining") or 0) if still_amb else len(entries)
            prev_sids = set(bucket.get("ambiguous_sids") or ()) if still_amb else set()
            prev_ws = set(bucket.get("ambiguous_workspaces") or ()) if still_amb else set()
            entries.append(
                {
                    "id": call_id_s or secrets.token_hex(8),
                    "sid": sid_s,
                    "workspace": ws_s,
                    "ts": now,
                }
            )
            entries = entries[-32:]
            distinct_sids = sorted({str(e.get("sid") or "").strip() for e in entries if e.get("sid")} | prev_sids)
            distinct_ws = sorted(
                {str(e.get("workspace") or "").strip() for e in entries if str(e.get("workspace") or "").strip()}
                | {str(w).strip() for w in prev_ws if str(w).strip()}
            )
            if len(distinct_sids) > 1 or still_amb:
                bucket = {
                    "entries": entries,
                    "ambiguous": True,
                    "ambiguous_sids": distinct_sids,
                    "ambiguous_workspaces": distinct_ws,
                    "ambiguous_remaining": max(len(entries), prev_rem + 1),
                    "ambiguous_ts": now,
                }
            else:
                bucket = {
                    "entries": entries,
                    "ambiguous": False,
                    "ambiguous_sids": [],
                    "ambiguous_workspaces": [],
                    "ambiguous_remaining": 0,
                    "ambiguous_ts": 0.0,
                }
            by_fp[fp] = bucket
            _save_json_dict(path, state)
        return fp
    except Exception:
        return ""


def resolve_mcp_read_handoff(
    *,
    requests: Sequence[Mapping[str, Any]],
    max_bytes: Any = None,
    call_id: str = "",
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Resolve handoff identity for an in-flight ``fb_read_slices`` call without cross-session attribution.

    Returns a structured dict with ``status`` in ``{"matched", "ambiguous", "missing"}``.
    When multiple distinct sessions have overlapping identical fingerprints and no exact ``call_id``
    was supplied, returns ``status="ambiguous"`` and ``sid=""`` for every colliding call regardless of
    consumption order.
    """
    args_probe: dict[str, Any] = {"requests": list(requests or ())}
    if max_bytes is not None:
        args_probe["max_bytes"] = max_bytes
    fp = _canonical_read_slices_fp(args_probe)
    call_id_s = str(call_id or "").strip()
    missing_res = {
        "status": "missing",
        "sid": "",
        "workspace": "",
        "correlation": "none",
        "ambiguous": False,
        "reason": "handoff_missing",
        "distinct_sid_count": 0,
    }
    if not fp:
        return missing_res
    try:
        ddir = _resolve_data_dir(data_dir)
        path = ddir / _HANDOFF_FILENAME
        lock = ddir / _HANDOFF_LOCK
        if not path.is_file():
            return missing_res
        now = time.time()
        with file_flock(lock, timeout_sec=0.5):
            state = _normalize_handoff_state(_load_json_dict(path), now)
            by_token: dict[str, dict[str, Any]] = state["by_token"]
            by_fp: dict[str, dict[str, Any]] = state["by_fp"]

            # 1. Exact call-bound correlation when transport provides call_id / tool_use_id
            if call_id_s:
                tok = by_token.pop(call_id_s, None)
                if isinstance(tok, dict) and str(tok.get("fp") or "") == fp:
                    bucket = by_fp.get(fp)
                    if isinstance(bucket, dict):
                        rem_entries = [e for e in (bucket.get("entries") or []) if str(e.get("id") or "") != call_id_s]
                        if bucket.get("ambiguous"):
                            rem_cnt = max(0, int(bucket.get("ambiguous_remaining") or 0) - 1)
                            if rem_cnt > 0:
                                bucket["entries"] = rem_entries
                                bucket["ambiguous_remaining"] = rem_cnt
                                by_fp[fp] = bucket
                            elif rem_entries:
                                rem_sids = {str(e.get("sid") or "") for e in rem_entries if e.get("sid")}
                                by_fp[fp] = {
                                    "entries": rem_entries,
                                    "ambiguous": len(rem_sids) > 1,
                                    "ambiguous_sids": sorted(rem_sids) if len(rem_sids) > 1 else [],
                                    "ambiguous_remaining": len(rem_entries) if len(rem_sids) > 1 else 0,
                                    "ambiguous_ts": now if len(rem_sids) > 1 else 0.0,
                                }
                            else:
                                by_fp.pop(fp, None)
                        elif rem_entries:
                            bucket["entries"] = rem_entries
                            by_fp[fp] = bucket
                        else:
                            by_fp.pop(fp, None)
                    _save_json_dict(path, state)
                    return {
                        "status": "matched",
                        "sid": str(tok.get("sid") or "").strip(),
                        "workspace": str(tok.get("workspace") or "").strip(),
                        "correlation": "call_id",
                        "ambiguous": False,
                        "reason": "matched_call_id",
                        "distinct_sid_count": 1,
                    }
                _save_json_dict(path, state)
                return {
                    **missing_res,
                    "reason": "call_id_not_found",
                }

            # 2. Fingerprint-only correlation (shared MCP without request-bound call_id)
            bucket = by_fp.get(fp)
            if not isinstance(bucket, dict):
                _save_json_dict(path, state)
                return missing_res
            entries: list[dict[str, Any]] = list(bucket.get("entries") or [])
            still_amb = bool(bucket.get("ambiguous")) and int(bucket.get("ambiguous_remaining") or 0) > 0
            distinct_sids = sorted(
                {str(e.get("sid") or "").strip() for e in entries if e.get("sid")}
                | (set(bucket.get("ambiguous_sids") or ()) if still_amb else set())
            )
            if still_amb or len(distinct_sids) > 1:
                distinct_ws = sorted(
                    {str(e.get("workspace") or "").strip() for e in entries if str(e.get("workspace") or "").strip()}
                    | ({str(w).strip() for w in (bucket.get("ambiguous_workspaces") or ()) if str(w).strip()} if still_amb else set())
                )
                distinct_ws_norm = {w.lower() for w in distinct_ws}
                shared_ws = distinct_ws[0] if len(distinct_ws_norm) == 1 else ""
                rem_before = max(len(entries), int(bucket.get("ambiguous_remaining") or 0))
                rem_after = max(0, rem_before - 1)
                if entries:
                    entries.pop(0)
                if rem_after > 0:
                    by_fp[fp] = {
                        "entries": entries,
                        "ambiguous": True,
                        "ambiguous_sids": distinct_sids,
                        "ambiguous_workspaces": distinct_ws,
                        "ambiguous_remaining": rem_after,
                        "ambiguous_ts": float(bucket.get("ambiguous_ts") or now),
                    }
                else:
                    by_fp.pop(fp, None)
                _save_json_dict(path, state)
                return {
                    "status": "ambiguous",
                    "sid": "",
                    "workspace": "",
                    "shared_workspace": shared_ws,
                    "correlation": "none",
                    "ambiguous": True,
                    "reason": "ambiguous_concurrent_sessions",
                    "distinct_sid_count": max(2, len(distinct_sids)),
                }

            if entries and len(distinct_sids) == 1:
                hit = entries.pop(0)
                if entries:
                    bucket["entries"] = entries
                    by_fp[fp] = bucket
                else:
                    by_fp.pop(fp, None)
                _save_json_dict(path, state)
                return {
                    "status": "matched",
                    "sid": str(hit.get("sid") or "").strip(),
                    "workspace": str(hit.get("workspace") or "").strip(),
                    "correlation": "unique_fp",
                    "ambiguous": False,
                    "reason": "matched_unique_session",
                    "distinct_sid_count": 1,
                }

            by_fp.pop(fp, None)
            _save_json_dict(path, state)
    except Exception:
        pass
    return missing_res


def consume_mcp_read_handoff(
    *,
    requests: Sequence[Mapping[str, Any]],
    max_bytes: Any = None,
    call_id: str = "",
    data_dir: Path | str | None = None,
) -> tuple[str, str]:
    """Resolve ``(sid, workspace)`` for an in-flight ``fb_read_slices`` call, or ``("", "")`` when missing/ambiguous."""
    res = resolve_mcp_read_handoff(
        requests=requests,
        max_bytes=max_bytes,
        call_id=call_id,
        data_dir=data_dir,
    )
    if res.get("status") == "matched":
        return str(res.get("sid") or "").strip(), str(res.get("workspace") or "").strip()
    return "", ""


def _canonical_mcp_tool_fp(tool_name: str, args: Mapping[str, Any] | None) -> str:
    t_low = str(tool_name or "").strip().rsplit("__", 1)[-1].rsplit(":", 1)[-1].strip().lower()
    if not t_low:
        return ""
    norm_args: dict[str, Any] = {}
    if isinstance(args, Mapping):
        for k in sorted(args.keys()):
            v = args.get(k)
            if v is not None:
                norm_args[str(k)] = v
    raw = json.dumps({"tool": t_low, "args": norm_args}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


def _normalize_tool_ws_handoff_state(raw: Any, now: float) -> dict[str, Any]:
    by_token: dict[str, dict[str, Any]] = {}
    by_fp: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict) or raw.get("v") != 1:
        return {"v": 1, "by_token": by_token, "by_fp": by_fp}
    raw_tokens = raw.get("by_token") if isinstance(raw.get("by_token"), dict) else {}
    for tok, rec in raw_tokens.items():
        if not isinstance(rec, dict):
            continue
        ts = float(rec.get("ts") or 0.0)
        ws_v = str(rec.get("workspace") or "").strip()
        if ws_v and (now - ts) <= _HANDOFF_TTL_SEC:
            by_token[str(tok)] = {
                "sid": str(rec.get("sid") or "").strip(),
                "workspace": ws_v,
                "fp": str(rec.get("fp") or "").strip(),
                "ts": ts,
            }
    raw_fps = raw.get("by_fp") if isinstance(raw.get("by_fp"), dict) else {}
    for fp, bucket in raw_fps.items():
        if not isinstance(bucket, dict):
            continue
        entries: list[dict[str, Any]] = []
        for ent in bucket.get("entries") or []:
            if not isinstance(ent, dict):
                continue
            ts = float(ent.get("ts") or 0.0)
            ws_v = str(ent.get("workspace") or "").strip()
            if ws_v and (now - ts) <= _HANDOFF_TTL_SEC:
                entries.append(
                    {
                        "id": str(ent.get("id") or ""),
                        "sid": str(ent.get("sid") or "").strip(),
                        "workspace": ws_v,
                        "ts": ts,
                    }
                )
        amb_ts = float(bucket.get("ambiguous_ts") or 0.0)
        amb_rem = max(0, int(bucket.get("ambiguous_remaining") or 0))
        amb_active = bool(bucket.get("ambiguous")) and amb_rem > 0 and (now - amb_ts) <= _HANDOFF_TTL_SEC
        amb_ws = (
            sorted({str(w).strip() for w in (bucket.get("ambiguous_workspaces") or []) if str(w).strip()})
            if amb_active
            else []
        )
        if entries or amb_active:
            by_fp[str(fp)] = {
                "entries": entries[-32:],
                "ambiguous": amb_active,
                "ambiguous_workspaces": amb_ws,
                "ambiguous_remaining": amb_rem if amb_active else 0,
                "ambiguous_ts": amb_ts if amb_active else 0.0,
            }
    return {"v": 1, "by_token": by_token, "by_fp": by_fp}


def record_mcp_tool_workspace_handoff(
    *,
    tool_name: str,
    args: Mapping[str, Any] | None,
    sid: str = "",
    workspace: Path | str | None = None,
    call_id: str = "",
    data_dir: Path | str | None = None,
) -> str:
    """Bind an allowed MCP tool call's workspace so a shared MCP server resolves relative paths to the caller's workspace."""
    ws_s = str(workspace or "").strip()
    if not ws_s:
        return ""
    fp = _canonical_mcp_tool_fp(tool_name, args)
    if not fp:
        return ""
    sid_s = str(sid or "").strip()
    call_id_s = str(call_id or "").strip()
    try:
        ddir = _resolve_data_dir(data_dir)
        path = ddir / _TOOL_WS_HANDOFF_FILENAME
        lock = ddir / _TOOL_WS_HANDOFF_LOCK
        now = time.time()
        with file_flock(lock, timeout_sec=0.5):
            state = _normalize_tool_ws_handoff_state(_load_json_dict(path), now)
            by_token: dict[str, dict[str, Any]] = state["by_token"]
            by_fp: dict[str, dict[str, Any]] = state["by_fp"]
            if call_id_s:
                by_token[call_id_s] = {
                    "sid": sid_s,
                    "workspace": ws_s,
                    "fp": fp,
                    "ts": now,
                }
            bucket = by_fp.get(fp) or {
                "entries": [],
                "ambiguous": False,
                "ambiguous_workspaces": [],
                "ambiguous_remaining": 0,
                "ambiguous_ts": 0.0,
            }
            entries: list[dict[str, Any]] = list(bucket.get("entries") or [])
            still_amb = bool(bucket.get("ambiguous")) and int(bucket.get("ambiguous_remaining") or 0) > 0
            prev_rem = int(bucket.get("ambiguous_remaining") or 0) if still_amb else len(entries)
            prev_ws = set(bucket.get("ambiguous_workspaces") or ()) if still_amb else set()
            entries.append(
                {
                    "id": call_id_s or secrets.token_hex(8),
                    "sid": sid_s,
                    "workspace": ws_s,
                    "ts": now,
                }
            )
            entries = entries[-32:]
            distinct_ws = sorted(
                {str(e.get("workspace") or "").strip().lower() for e in entries if e.get("workspace")}
                | {w.lower() for w in prev_ws if w}
            )
            if len(distinct_ws) > 1 or still_amb:
                bucket = {
                    "entries": entries,
                    "ambiguous": True,
                    "ambiguous_workspaces": sorted(
                        {str(e.get("workspace") or "").strip() for e in entries if e.get("workspace")} | prev_ws
                    ),
                    "ambiguous_remaining": max(len(entries), prev_rem + 1),
                    "ambiguous_ts": now,
                }
            else:
                bucket = {
                    "entries": entries,
                    "ambiguous": False,
                    "ambiguous_workspaces": [],
                    "ambiguous_remaining": 0,
                    "ambiguous_ts": 0.0,
                }
            by_fp[fp] = bucket
            _save_json_dict(path, state)
        return fp
    except Exception:
        return ""


def resolve_mcp_tool_workspace_handoff(
    *,
    tool_name: str,
    args: Mapping[str, Any] | None,
    call_id: str = "",
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Resolve the calling session's workspace for an in-flight MCP tool call; fail closed on cross-workspace ambiguity."""
    fp = _canonical_mcp_tool_fp(tool_name, args)
    call_id_s = str(call_id or "").strip()
    missing_res = {
        "status": "missing",
        "workspace": "",
        "sid": "",
        "correlation": "none",
        "ambiguous": False,
        "reason": "handoff_missing",
    }
    if not fp:
        return missing_res
    try:
        ddir = _resolve_data_dir(data_dir)
        path = ddir / _TOOL_WS_HANDOFF_FILENAME
        lock = ddir / _TOOL_WS_HANDOFF_LOCK
        if not path.is_file():
            return missing_res
        now = time.time()
        with file_flock(lock, timeout_sec=0.5):
            state = _normalize_tool_ws_handoff_state(_load_json_dict(path), now)
            by_token: dict[str, dict[str, Any]] = state["by_token"]
            by_fp: dict[str, dict[str, Any]] = state["by_fp"]

            if call_id_s:
                tok = by_token.pop(call_id_s, None)
                if isinstance(tok, dict) and str(tok.get("fp") or "") == fp:
                    bucket = by_fp.get(fp)
                    if isinstance(bucket, dict):
                        rem_entries = [e for e in (bucket.get("entries") or []) if str(e.get("id") or "") != call_id_s]
                        if bucket.get("ambiguous"):
                            rem_cnt = max(0, int(bucket.get("ambiguous_remaining") or 0) - 1)
                            if rem_cnt > 0:
                                bucket["entries"] = rem_entries
                                bucket["ambiguous_remaining"] = rem_cnt
                                by_fp[fp] = bucket
                            elif rem_entries:
                                rem_ws = {str(e.get("workspace") or "").strip().lower() for e in rem_entries if e.get("workspace")}
                                by_fp[fp] = {
                                    "entries": rem_entries,
                                    "ambiguous": len(rem_ws) > 1,
                                    "ambiguous_workspaces": sorted(
                                        {str(e.get("workspace") or "").strip() for e in rem_entries if e.get("workspace")}
                                    )
                                    if len(rem_ws) > 1
                                    else [],
                                    "ambiguous_remaining": len(rem_entries) if len(rem_ws) > 1 else 0,
                                    "ambiguous_ts": now if len(rem_ws) > 1 else 0.0,
                                }
                            else:
                                by_fp.pop(fp, None)
                        elif rem_entries:
                            bucket["entries"] = rem_entries
                            by_fp[fp] = bucket
                        else:
                            by_fp.pop(fp, None)
                    _save_json_dict(path, state)
                    return {
                        "status": "matched",
                        "workspace": str(tok.get("workspace") or "").strip(),
                        "sid": str(tok.get("sid") or "").strip(),
                        "correlation": "call_id",
                        "ambiguous": False,
                        "reason": "matched_call_id",
                    }
                _save_json_dict(path, state)
                return {**missing_res, "reason": "call_id_not_found"}

            bucket = by_fp.get(fp)
            if not isinstance(bucket, dict):
                _save_json_dict(path, state)
                return missing_res
            entries: list[dict[str, Any]] = list(bucket.get("entries") or [])
            still_amb = bool(bucket.get("ambiguous")) and int(bucket.get("ambiguous_remaining") or 0) > 0
            distinct_ws_norm = sorted(
                {str(e.get("workspace") or "").strip().lower() for e in entries if e.get("workspace")}
                | ({str(w).strip().lower() for w in (bucket.get("ambiguous_workspaces") or ()) if str(w).strip()} if still_amb else set())
            )
            if still_amb or len(distinct_ws_norm) > 1:
                rem_before = max(len(entries), int(bucket.get("ambiguous_remaining") or 0))
                rem_after = max(0, rem_before - 1)
                if entries:
                    entries.pop(0)
                if rem_after > 0:
                    by_fp[fp] = {
                        "entries": entries,
                        "ambiguous": True,
                        "ambiguous_workspaces": list(bucket.get("ambiguous_workspaces") or []),
                        "ambiguous_remaining": rem_after,
                        "ambiguous_ts": float(bucket.get("ambiguous_ts") or now),
                    }
                else:
                    by_fp.pop(fp, None)
                _save_json_dict(path, state)
                return {
                    "status": "ambiguous",
                    "workspace": "",
                    "sid": "",
                    "correlation": "none",
                    "ambiguous": True,
                    "reason": "ambiguous_concurrent_workspaces",
                }

            if entries and len(distinct_ws_norm) == 1:
                distinct_sids = {str(e.get("sid") or "").strip() for e in entries if e.get("sid")}
                hit = entries.pop(0)
                if entries:
                    bucket["entries"] = entries
                    by_fp[fp] = bucket
                else:
                    by_fp.pop(fp, None)
                _save_json_dict(path, state)
                return {
                    "status": "matched",
                    "workspace": str(hit.get("workspace") or "").strip(),
                    "sid": str(hit.get("sid") or "").strip() if len(distinct_sids) == 1 else "",
                    "correlation": "unique_workspace_fp",
                    "ambiguous": False,
                    "reason": "matched_unique_workspace",
                }

            by_fp.pop(fp, None)
            _save_json_dict(path, state)
    except Exception:
        pass
    return missing_res


def append_anti_reread_event(
    *,
    sid: str,
    tool_name: str,
    attempted_duplicate: bool,
    intervened: bool,
    action: str,
    path: str = "",
    requested_range: str = "",
    covered_ranges: Sequence[tuple[int, int]] = (),
    uncovered_ranges: Sequence[tuple[int, int]] = (),
    legitimate_reread_reason: str = "",
    invalidation_reason: str = "",
    false_block: bool = False,
    pack_hash: str = "",
    workspace: Path | str | None = None,
    data_dir: Path | str | None = None,
) -> None:
    """Append an auditable ``event_type='anti_reread'`` record to ``headshot_events.jsonl``."""
    try:
        from . import headshot as _hs

        ddir = _resolve_data_dir(data_dir)
        events_path, lock_path = _hs.resolve_headshot_events_paths(ddir)
        events_path.parent.mkdir(parents=True, exist_ok=True)
        ws_name, ws_disp = _hs.sanitize_headshot_workspace(workspace)
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "sid": str(sid or "")[:80],
            "event_type": "anti_reread",
            "pack_hash": str(pack_hash or "")[:32],
            "workspace": ws_name[:80],
            "workspace_path": ws_disp[:240],
            "tool_name": str(tool_name or "")[:48],
            "attempted_duplicate": bool(attempted_duplicate),
            "intervened": bool(intervened),
            "action": str(action or "")[:48],
            "path": str(path or "")[:240],
            "requested_range": str(requested_range or "")[:64],
            "covered_ranges": [[int(a), int(b)] for a, b in list(covered_ranges or ())[:8]],
            "uncovered_ranges": [[int(a), int(b)] for a, b in list(uncovered_ranges or ())[:8]],
            "legitimate_reread_reason": str(legitimate_reread_reason or "")[:64],
            "invalidation_reason": str(invalidation_reason or "")[:64],
            "false_block": bool(false_block),
        }
        line_bytes = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8", errors="replace")
        with file_flock(lock_path, timeout_sec=_hs._EVENTS_LOCK_TIMEOUT_S):
            with events_path.open("ab") as fh:
                fh.write(line_bytes)
    except Exception:
        pass


def set_session_reread_intent(
    *,
    sid: str,
    prompt: str,
    prompt_hash: str = "",
    workspace: Path | str | None = None,
    data_dir: Path | str | None = None,
) -> bool:
    """Update per-session explicit user re-read intent for the current turn."""
    sid_s = str(sid or "").strip()
    if not sid_s:
        return False
    wants_reread = detect_user_reread_request(prompt)
    try:
        ddir = _resolve_data_dir(data_dir)
        path = ddir / _EVIDENCE_FILENAME
        lock = ddir / _EVIDENCE_LOCK
        with file_flock(lock, timeout_sec=0.5):
            data = _load_json_dict(path)
            sess = data.get(sid_s)
            if not isinstance(sess, dict):
                if not wants_reread:
                    return False
                sess = {"slices": [], "ts": time.time()}
            sess["user_requested_reread"] = bool(wants_reread)
            sess["prompt_hash"] = str(prompt_hash or "")[:32]
            if workspace:
                sess["workspace"] = str(workspace)
            if wants_reread and sess.get("slices"):
                sess["slices"] = []
                sess["last_invalidation_reason"] = "user_requested_reread"
            sess["ts"] = time.time()
            data[sid_s] = sess
            _save_json_dict(path, data)
        if wants_reread:
            append_anti_reread_event(
                sid=sid_s,
                tool_name="pre_invocation",
                attempted_duplicate=False,
                intervened=False,
                action="invalidate",
                legitimate_reread_reason="user_requested_reread",
                invalidation_reason="user_requested_reread",
                workspace=workspace,
                data_dir=ddir,
            )
    except Exception:
        pass
    return wants_reread


def invalidate_delivered_evidence(
    *,
    sid: str,
    reason: str = "context_compacted",
    workspace: Path | str | None = None,
    data_dir: Path | str | None = None,
) -> int:
    """Clear active-context delivered slices for ``sid`` (e.g. after ``/compact``)."""
    sid_s = str(sid or "").strip()
    if not sid_s:
        return 0
    removed = 0
    try:
        ddir = _resolve_data_dir(data_dir)
        path = ddir / _EVIDENCE_FILENAME
        lock = ddir / _EVIDENCE_LOCK
        if not path.is_file():
            return 0
        with file_flock(lock, timeout_sec=0.5):
            data = _load_json_dict(path)
            sess = data.get(sid_s)
            if not isinstance(sess, dict):
                return 0
            old_slices = sess.get("slices")
            removed = len(old_slices) if isinstance(old_slices, list) else 0
            sess["slices"] = []
            sess["last_invalidation_reason"] = str(reason or "invalidated")[:64]
            sess["ts"] = time.time()
            data[sid_s] = sess
            _save_json_dict(path, data)
        if removed > 0:
            append_anti_reread_event(
                sid=sid_s,
                tool_name="lifecycle",
                attempted_duplicate=False,
                intervened=False,
                action="invalidate",
                invalidation_reason=str(reason or "invalidated"),
                workspace=workspace,
                data_dir=ddir,
            )
    except Exception:
        return 0
    return removed


def record_delivered_headshot_evidence(
    *,
    sid: str,
    pack_hash: str,
    verified_render_slices: Sequence[Mapping[str, Any]],
    verify_payload: str,
    workspace: Path | str | None = None,
    prompt_hash: str = "",
    is_delta: bool = False,
    data_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Persist complete, full-block-verified, non-redacted Head-Shot verbatim slices for ``sid``."""
    sid_s = str(sid or "").strip()
    if not sid_s or not verify_payload or not verified_render_slices:
        return []
    now = time.time()
    compact_ep = _get_sid_compact_epoch(sid_s, data_dir=data_dir)
    accepted: list[dict[str, Any]] = []
    ws_root = Path(workspace).resolve() if workspace else None
    for vs in verified_render_slices:
        if not isinstance(vs, Mapping):
            continue
        if not vs.get("credit_eligible"):
            continue
        if vs.get("had_redaction") or vs.get("partial") or vs.get("truncated"):
            continue
        ap_raw = str(vs.get("abs_path") or "").strip()
        blk = str(vs.get("block") or "")
        rs = vs.get("read_sig")
        try:
            s_ln = int(vs.get("start_line") or 0)
            e_ln = int(vs.get("end_line") or 0)
            tot_ln = int(vs.get("total_lines") or 0)
        except (TypeError, ValueError):
            continue
        if not ap_raw or not blk or s_ln <= 0 or e_ln < s_ln or not is_valid_file_sig(rs):
            continue
        # Fail-closed: full verbatim block MUST appear intact in final delivered payload.
        if blk not in verify_payload:
            continue
        # Verify exact contiguous line count in block matches [s_ln..e_ln].
        blk_lines = blk.splitlines()
        if len(blk_lines) != (e_ln - s_ln + 1):
            continue
        p_obj = Path(ap_raw)
        live_sig = _file_sig(p_obj)
        if not live_sig or live_sig != str(rs):
            continue
        rel_s = str(vs.get("path") or "").strip()
        if not rel_s and ws_root is not None:
            try:
                rel_s = p_obj.resolve().relative_to(ws_root).as_posix()
            except (OSError, ValueError):
                rel_s = p_obj.name
        accepted.append(
            {
                "key": _norm_key(p_obj),
                "abs_path": str(p_obj.resolve()),
                "rel_path": rel_s or p_obj.name,
                "start_line": s_ln,
                "end_line": e_ln,
                "total_lines": tot_ln,
                "eof_reached": bool(vs.get("eof_reached") or (tot_ln > 0 and e_ln >= tot_ln)),
                "read_sig": str(rs),
                "pack_hash": str(pack_hash or "")[:32],
                "prompt_hash": str(prompt_hash or "")[:32],
                "delivered_ts": now,
                "compact_epoch": compact_ep,
            }
        )
    if not accepted:
        return []
    try:
        ddir = _resolve_data_dir(data_dir)
        path = ddir / _EVIDENCE_FILENAME
        lock = ddir / _EVIDENCE_LOCK
        with file_flock(lock, timeout_sec=0.5):
            data = _load_json_dict(path)
            sess = data.get(sid_s) if isinstance(data.get(sid_s), dict) else {}
            existing: list[dict[str, Any]] = []
            if isinstance(sess.get("slices"), list):
                for old in sess["slices"]:
                    if not isinstance(old, dict):
                        continue
                    old_ts = float(old.get("delivered_ts") or 0.0)
                    old_ep = float(old.get("compact_epoch") or 0.0)
                    if (now - old_ts) > _DEFAULT_TTL_SEC:
                        continue
                    if compact_ep > old_ep and old_ts <= compact_ep:
                        continue
                    existing.append(old)
            # Merge new slices (replacing stale sigs for the same file key)
            new_sig_by_key = {s["key"]: s["read_sig"] for s in accepted}
            kept = [
                old
                for old in existing
                if old.get("key") not in new_sig_by_key or old.get("read_sig") == new_sig_by_key[old.get("key")]
            ]
            kept.extend(accepted)
            sess_out = {
                "workspace": str(workspace or sess.get("workspace") or ""),
                "pack_hash": str(pack_hash or "")[:32],
                "prompt_hash": str(prompt_hash or "")[:32],
                "user_requested_reread": False if not is_delta else bool(sess.get("user_requested_reread")),
                "slices": kept[-48:],
                "ts": now,
            }
            data[sid_s] = sess_out
            if len(data) > _MAX_SESSIONS:
                ordered = sorted(
                    data.items(),
                    key=lambda kv: float((kv[1] or {}).get("ts") or 0.0) if isinstance(kv[1], dict) else 0.0,
                    reverse=True,
                )
                data = dict(ordered[:_MAX_SESSIONS])
            _save_json_dict(path, data)
    except Exception:
        return []
    return accepted


def _resolve_symbol_span(path: Path, symbol_query: str) -> tuple[int, int] | None:
    """Resolve exact ``(start_line, end_line)`` of ``symbol_query`` in ``path`` if unambiguous."""
    q = str(symbol_query or "").strip()
    if not q or not path.is_file():
        return None
    try:
        from .symbol_reader import extract_symbol

        code, sym_out, _, _, _ = extract_symbol(path, q, max_bytes=2048, signatures_only=True)
        if code != 0 or not sym_out:
            return None
        m = re.search(r"\[frostbyte symbol:[^\]]*\bL(\d+)-L(\d+)\b", sym_out)
        if m:
            s_ln, e_ln = int(m.group(1)), int(m.group(2))
            if s_ln > 0 and e_ln >= s_ln:
                return (s_ln, e_ln)
        m2 = re.search(r"\bL(\d+)-L(\d+)\b", sym_out.splitlines()[0] if sym_out else "")
        if m2:
            s_ln, e_ln = int(m2.group(1)), int(m2.group(2))
            if s_ln > 0 and e_ln >= s_ln:
                return (s_ln, e_ln)
    except Exception:
        return None
    return None


def _count_lines_fast(path: Path) -> int:
    try:
        with path.open("rb") as fh:
            data = fh.read()
        if not data:
            return 0
        return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
    except OSError:
        return 0


def has_fresh_delivered_verbatim_for_file(
    *,
    sid: str,
    path: Path | str,
    pack_hash: str = "",
    workspace: Path | str | None = None,
    data_dir: Path | str | None = None,
    ttl_sec: float = _DEFAULT_TTL_SEC,
) -> tuple[bool, str]:
    """Return ``(is_fresh, reason)`` verifying ``sid`` holds unchanged on-disk delivered verbatim evidence for ``path``."""
    sid_s = str(sid or "").strip()
    if not sid_s:
        return False, "session_mismatch"
    p_obj = path if isinstance(path, Path) else _resolve_tool_path(str(path or ""), workspace)
    if p_obj is None or not p_obj.is_file():
        return False, "file_missing"
    ddir = _resolve_data_dir(data_dir)
    ev_path = ddir / _EVIDENCE_FILENAME
    lock = ddir / _EVIDENCE_LOCK
    if not ev_path.is_file():
        return False, "no_active_delivered_evidence"
    key = _norm_key(p_obj)
    ph_s = str(pack_hash or "").strip()
    now = time.time()
    compact_ep = _get_sid_compact_epoch(sid_s, data_dir=ddir)
    try:
        with file_flock(lock, timeout_sec=0.5):
            data = _load_json_dict(ev_path)
            sess = data.get(sid_s)
            if not isinstance(sess, dict):
                return False, "session_mismatch"
            if sess.get("user_requested_reread"):
                return False, "user_requested_reread"
            raw_slices = sess.get("slices")
            if not isinstance(raw_slices, list) or not raw_slices:
                return False, "no_active_delivered_evidence"
            live_sig = _file_sig(p_obj)
            if not live_sig:
                return False, "unreadable_file"
            saw_for_file = False
            for sl in raw_slices:
                if not isinstance(sl, dict) or sl.get("key") != key:
                    continue
                if ph_s and str(sl.get("pack_hash") or sess.get("pack_hash") or "").strip() != ph_s:
                    continue
                saw_for_file = True
                d_ts = float(sl.get("delivered_ts") or 0.0)
                d_ep = float(sl.get("compact_epoch") or 0.0)
                if compact_ep > d_ep and d_ts <= compact_ep:
                    return False, "context_compacted"
                if (now - d_ts) > float(ttl_sec):
                    return False, "ttl_expired"
                if str(sl.get("read_sig") or "") == live_sig:
                    return True, "fresh_delivered_verbatim"
            return (False, "content_changed") if saw_for_file else (False, "path_not_delivered")
    except Exception:
        return False, "state_error"


def evaluate_read_request_against_delivered(
    *,
    sid: str,
    path: Path,
    start_line: int | None = None,
    end_line: int | None = None,
    max_lines: int | None = None,
    symbol: str = "",
    derived_view: bool = False,
    data_dir: Path | str | None = None,
    ttl_sec: float = _DEFAULT_TTL_SEC,
) -> dict[str, Any]:
    """Evaluate a single file read request against active-context delivered Head-Shot slices.

    Returns a dict with ``status`` in:
      - ``"full_duplicate"``: 100% covered, unchanged SHA-256, active context -> intervene!
      - ``"partial_overlap"``: partially covered -> fetch only ``uncovered_ranges`` + note ``covered_ranges``.
      - ``"allow"``: legitimate read with auditable ``reason`` (and optional ``invalidation_reason``).
    """
    sid_s = str(sid or "").strip()
    if derived_view:
        return {"status": "allow", "reason": "derived_view_requested", "invalidation_reason": ""}
    if not sid_s:
        return {"status": "allow", "reason": "session_mismatch", "invalidation_reason": ""}
    if not path.is_file():
        return {"status": "allow", "reason": "file_missing", "invalidation_reason": ""}

    ddir = _resolve_data_dir(data_dir)
    ev_path = ddir / _EVIDENCE_FILENAME
    lock = ddir / _EVIDENCE_LOCK
    if not ev_path.is_file():
        return {"status": "allow", "reason": "no_active_delivered_evidence", "invalidation_reason": ""}

    key = _norm_key(path)
    now = time.time()
    compact_ep = _get_sid_compact_epoch(sid_s, data_dir=ddir)
    matching_slices: list[dict[str, Any]] = []
    pack_hash = ""
    invalidation_reason = ""

    try:
        with file_flock(lock, timeout_sec=0.5):
            data = _load_json_dict(ev_path)
            sess = data.get(sid_s)
            if not isinstance(sess, dict):
                return {"status": "allow", "reason": "session_mismatch", "invalidation_reason": ""}
            if sess.get("user_requested_reread"):
                return {"status": "allow", "reason": "user_requested_reread", "invalidation_reason": ""}
            raw_slices = sess.get("slices")
            if not isinstance(raw_slices, list) or not raw_slices:
                return {"status": "allow", "reason": "no_active_delivered_evidence", "invalidation_reason": ""}

            # Partition slices for this file vs others, checking compaction & TTL
            kept_all: list[dict[str, Any]] = []
            had_compacted = False
            had_expired = False
            for sl in raw_slices:
                if not isinstance(sl, dict):
                    continue
                d_ts = float(sl.get("delivered_ts") or 0.0)
                d_ep = float(sl.get("compact_epoch") or 0.0)
                if compact_ep > d_ep and d_ts <= compact_ep:
                    if sl.get("key") == key:
                        had_compacted = True
                    continue
                if (now - d_ts) > float(ttl_sec):
                    if sl.get("key") == key:
                        had_expired = True
                    continue
                kept_all.append(sl)

            if had_compacted or had_expired:
                sess["slices"] = kept_all
                sess["last_invalidation_reason"] = "context_compacted" if had_compacted else "ttl_expired"
                data[sid_s] = sess
                _save_json_dict(ev_path, data)

            file_slices = [sl for sl in kept_all if sl.get("key") == key]
            if not file_slices:
                if had_compacted:
                    return {"status": "allow", "reason": "context_compacted", "invalidation_reason": "context_compacted"}
                if had_expired:
                    return {"status": "allow", "reason": "ttl_expired", "invalidation_reason": "ttl_expired"}
                return {"status": "allow", "reason": "path_not_delivered", "invalidation_reason": ""}

            # Live SHA-256 content identity verification (catches identical-size & identical-mtime mutations!)
            live_sig = _file_sig(path)
            if not live_sig:
                return {"status": "allow", "reason": "unreadable_file", "invalidation_reason": ""}
            valid_for_file = [sl for sl in file_slices if str(sl.get("read_sig") or "") == live_sig]
            if len(valid_for_file) != len(file_slices):
                # Drop stale slices for this file immediately
                sess["slices"] = [sl for sl in kept_all if sl.get("key") != key or str(sl.get("read_sig") or "") == live_sig]
                sess["last_invalidation_reason"] = "content_changed"
                data[sid_s] = sess
                _save_json_dict(ev_path, data)
                invalidation_reason = "content_changed"
            if not valid_for_file:
                return {"status": "allow", "reason": "content_changed", "invalidation_reason": "content_changed"}
            matching_slices = valid_for_file
            pack_hash = str(valid_for_file[-1].get("pack_hash") or sess.get("pack_hash") or "")
    except Exception:
        return {"status": "allow", "reason": "state_error_fail_open", "invalidation_reason": ""}

    # Determine requested [req_s..req_e]
    sym_s = str(symbol or "").strip()
    if sym_s:
        sym_span = _resolve_symbol_span(path, sym_s)
        if sym_span is None:
            return {"status": "allow", "reason": "symbol_span_unresolved", "invalidation_reason": invalidation_reason}
        req_s, req_e = sym_span
    else:
        req_s = max(1, int(start_line)) if (isinstance(start_line, int) and not isinstance(start_line, bool) and start_line > 0) else 1
        req_e: int | None = None
        if isinstance(end_line, int) and not isinstance(end_line, bool) and end_line >= req_s:
            req_e = int(end_line)
        if isinstance(max_lines, int) and not isinstance(max_lines, bool) and max_lines > 0:
            ml_e = req_s + int(max_lines) - 1
            req_e = min(req_e, ml_e) if req_e is not None else ml_e

    # Determine authoritative total_lines (file SHA-256 already verified unchanged!)
    eof_delivered = any(bool(sl.get("eof_reached")) for sl in matching_slices)
    known_totals = [int(sl.get("total_lines") or 0) for sl in matching_slices if int(sl.get("total_lines") or 0) > 0]
    total_lines = max(known_totals) if known_totals else _count_lines_fast(path)
    if total_lines <= 0:
        return {"status": "allow", "reason": "empty_file", "invalidation_reason": invalidation_reason}

    if req_e is None:
        req_e = total_lines
    elif req_e > total_lines:
        # Only clamp past-EOF requests to total_lines when total_lines is authoritative (SHA-256 verified)
        req_e = total_lines

    if req_s > total_lines:
        return {"status": "allow", "reason": "range_past_eof", "invalidation_reason": invalidation_reason}
    if req_e < req_s:
        req_e = req_s

    covered_all = _merge_ranges(
        [(int(sl["start_line"]), int(sl["end_line"])) for sl in matching_slices]
    )
    uncovered = subtract_ranges((req_s, req_e), covered_all)
    rel_display = str(matching_slices[-1].get("rel_path") or path.name)
    live_sig_disp = str(matching_slices[-1].get("read_sig") or "")
    covered_overlapping = [
        (max(req_s, cs), min(req_e, ce))
        for cs, ce in covered_all
        if not (ce < req_s or cs > req_e)
    ]

    if not uncovered:
        return {
            "status": "full_duplicate",
            "reason": "already_delivered_in_active_headshot_context",
            "invalidation_reason": invalidation_reason,
            "rel_path": rel_display,
            "requested_range": (req_s, req_e),
            "covered_ranges": covered_all,
            "covered_overlapping": covered_overlapping,
            "uncovered_ranges": [],
            "total_lines": total_lines,
            "eof_reached": eof_delivered,
            "read_sig": live_sig_disp,
            "pack_hash": pack_hash,
        }

    if covered_overlapping:
        return {
            "status": "partial_overlap",
            "reason": "partial_overlap_with_active_headshot_context",
            "invalidation_reason": invalidation_reason,
            "rel_path": rel_display,
            "requested_range": (req_s, req_e),
            "covered_ranges": covered_all,
            "covered_overlapping": covered_overlapping,
            "uncovered_ranges": uncovered,
            "total_lines": total_lines,
            "eof_reached": eof_delivered,
            "read_sig": live_sig_disp,
            "pack_hash": pack_hash,
        }

    return {
        "status": "allow",
        "reason": "range_uncovered",
        "invalidation_reason": invalidation_reason,
        "rel_path": rel_display,
        "requested_range": (req_s, req_e),
        "covered_ranges": covered_all,
        "uncovered_ranges": uncovered,
        "pack_hash": pack_hash,
    }


def _fmt_ranges(ranges: Sequence[tuple[int, int]]) -> str:
    return ", ".join(f"L{a}-L{b}" for a, b in ranges)


def format_reused_slice_block(ev: Mapping[str, Any], *, raw_path: str = "") -> str:
    """Render a compact, valid tool-contract reuse block (zero duplicate disk content)."""
    disp = str(raw_path or ev.get("rel_path") or "")
    rs, re_ln = ev.get("requested_range") or (0, 0)
    cov = _fmt_ranges(ev.get("covered_ranges") or ())
    eof_tag = ", EOF" if ev.get("eof_reached") else ""
    sig_short = str(ev.get("read_sig") or "")[:19]
    return (
        f"### {disp}:{rs}-{re_ln} [REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]\n"
        f"[anti-re-read: {disp} {cov} ({sig_short}...{eof_tag}) is already delivered verbatim in this session's active "
        "Head-Shot context and credited in ReadTracker. No duplicate disk read performed. Reuse the verbatim lines "
        "already in your context above (for literal edit mismatches such as indentation/whitespace, inspect exact "
        "spacing in that excerpt or edit by start_line/end_line). Request uncovered lines outside "
        f"{cov} if additional context is needed.]\n"
    )


def _resolve_tool_path(raw_p: str, workspace: Path | str | None) -> Path | None:
    s = str(raw_p or "").strip()
    if not s:
        return None
    if s.startswith("file:///"):
        import urllib.parse

        s = urllib.parse.unquote(s[8:])
    p = Path(s)
    if not p.is_absolute() and workspace:
        p = Path(workspace) / p
    return p


def evaluate_pre_tool_anti_reread(
    *,
    sid: str,
    tool_name: str,
    args: Mapping[str, Any] | None,
    workspace: Path | str | None = None,
    self_host: bool = False,
    call_id: str = "",
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """PreToolUse anti-re-read evaluator covering ``fb_read_slices``, native read tools, and symbol snippet tools."""
    t_low = str(tool_name or "").strip().strip("\"'").rsplit("__", 1)[-1].rsplit(":", 1)[-1].strip().strip("\"'").lower()
    if t_low not in ALL_ANTI_REREAD_TOOLS or not isinstance(args, Mapping):
        return {"action": "allow"}

    sid_s = str(sid or "").strip()
    ddir = _resolve_data_dir(data_dir)

    if t_low in _SLICE_READ_TOOLS:
        if self_host or not sid_s:
            # On self-host, process_hook_payload suppresses PreToolUse denies; Layer 2 inside fb_read_slices
            # handles reuse/narrowing directly via the handoff contract without emitting phantom denies.
            if sid_s:
                record_mcp_read_handoff(
                    args=args, sid=sid_s, workspace=workspace, call_id=call_id, data_dir=ddir
                )
            return {"action": "allow", "delegated_to_tool_contract": bool(self_host and sid_s)}

        reqs = args.get("requests")
        if not isinstance(reqs, Sequence) or isinstance(reqs, (str, bytes)) or not reqs:
            return {"action": "allow"}

        evals: list[tuple[Mapping[str, Any], dict[str, Any]]] = []
        for item in reqs[:25]:
            if not isinstance(item, Mapping):
                continue
            if item.get("source_id") is not None:
                evals.append((item, {"status": "allow", "reason": "source_id_read"}))
                continue
            raw_p = str(item.get("path") or "").strip()
            sym_q = str(item.get("symbol") or "").strip()
            derived = bool(
                item.get("outline")
                or item.get("skeleton")
                or item.get("signatures_only")
                or item.get("bundle")
                or item.get("query")
                or item.get("include_info")
                or (item.get("include_body") is False)
            )
            p_obj = _resolve_tool_path(raw_p, workspace) if raw_p else None
            if p_obj is None:
                evals.append((item, {"status": "allow", "reason": "path_unresolved"}))
                continue
            ev = evaluate_read_request_against_delivered(
                sid=sid_s,
                path=p_obj,
                start_line=item.get("start_line"),
                end_line=item.get("end_line"),
                max_lines=item.get("max_lines"),
                symbol=sym_q,
                derived_view=derived,
                data_dir=ddir,
            )
            evals.append((item, ev))

        if not evals:
            return {"action": "allow"}

        if all(ev.get("status") == "full_duplicate" for _, ev in evals):
            parts: list[str] = []
            for item, ev in evals:
                disp = str(item.get("path") or ev.get("rel_path") or "")
                rs, re_ln = ev.get("requested_range") or (0, 0)
                cov = _fmt_ranges(ev.get("covered_ranges") or ())
                parts.append(f"{disp} ({cov}, requested L{rs}-L{re_ln})")
                append_anti_reread_event(
                    sid=sid_s,
                    tool_name=t_low,
                    attempted_duplicate=True,
                    intervened=True,
                    action="deny_pre_tool",
                    path=disp,
                    requested_range=f"L{rs}-L{re_ln}",
                    covered_ranges=ev.get("covered_ranges") or (),
                    uncovered_ranges=[],
                    pack_hash=str(ev.get("pack_hash") or ""),
                    workspace=workspace,
                    data_dir=ddir,
                )
            reason = (
                "[FrostByte Anti-Re-Read] Blocked duplicate read: "
                + "; ".join(parts[:4])
                + " is already delivered verbatim in this session's active Head-Shot context (unchanged SHA-256, "
                "ReadTracker credited). Reuse the verbatim excerpt already in your context above (for literal edit "
                "whitespace/indentation mismatches, check exact spacing there or edit by start_line/end_line). "
                "Request uncovered lines if you need surrounding context."
            )
            return {"action": "deny", "reason": reason}

        # Mixed batch or partial overlap: let fb_read_slices reuse covered items & narrow partial overlaps!
        for item, ev in evals:
            if ev.get("invalidation_reason"):
                append_anti_reread_event(
                    sid=sid_s,
                    tool_name=t_low,
                    attempted_duplicate=False,
                    intervened=False,
                    action="allow_invalidated",
                    path=str(item.get("path") or ""),
                    legitimate_reread_reason=str(ev.get("reason") or ""),
                    invalidation_reason=str(ev.get("invalidation_reason") or ""),
                    workspace=workspace,
                    data_dir=ddir,
                )
        # Only publish handoff when PreToolUse actually allows the call to proceed to MCP
        # (never leave orphan handoff entries for denied calls that never reach MCP).
        if sid_s:
            record_mcp_read_handoff(
                args=args, sid=sid_s, workspace=workspace, call_id=call_id, data_dir=ddir
            )
        return {"action": "allow"}

    # Native read tools (view_file, read_file, open_file, sqz_read_file) and symbol tools (get_code_snippet, view_code_item)
    if not sid_s:
        return {"action": "allow"}

    raw_p = str(
        args.get("AbsolutePath")
        or args.get("Path")
        or args.get("path")
        or args.get("file_path")
        or args.get("File")
        or ""
    ).strip()
    sym_q = str(args.get("NodePath") or args.get("symbol") or args.get("qualified_name") or "").strip()
    if t_low == "get_code_snippet" and not raw_p and sym_q:
        # Resolve qualified_name like "pkg/mod.Func" or "src/foo.py::Func" when possible
        if "::" in sym_q:
            p_part, sym_part = sym_q.split("::", 1)
            raw_p, sym_q = p_part.strip(), sym_part.strip()
        elif "." in sym_q:
            mod_part, sym_part = sym_q.rsplit(".", 1)
            cand_py = _resolve_tool_path(mod_part.replace(".", "/") + ".py", workspace)
            if cand_py is not None and cand_py.is_file():
                raw_p, sym_q = str(cand_py), sym_part.strip()
    p_obj = _resolve_tool_path(raw_p, workspace) if raw_p else None
    if p_obj is None:
        return {"action": "allow"}

    s_val = args.get("StartLine") if args.get("StartLine") is not None else args.get("start_line")
    e_val = args.get("EndLine") if args.get("EndLine") is not None else args.get("end_line")
    ml_val: int | None = None
    if t_low == "sqz_read_file":
        s_val = args.get("offset", 1)
        ml_val = args.get("limit")

    ev = evaluate_read_request_against_delivered(
        sid=sid_s,
        path=p_obj,
        start_line=s_val if isinstance(s_val, int) and not isinstance(s_val, bool) else None,
        end_line=e_val if isinstance(e_val, int) and not isinstance(e_val, bool) else None,
        max_lines=ml_val if isinstance(ml_val, int) and not isinstance(ml_val, bool) else None,
        symbol=sym_q if t_low in _SYMBOL_READ_TOOLS else "",
        derived_view=False,
        data_dir=ddir,
    )

    status = ev.get("status")
    rs, re_ln = ev.get("requested_range") or (0, 0)
    if status == "full_duplicate":
        cov = _fmt_ranges(ev.get("covered_ranges") or ())
        if not self_host:
            append_anti_reread_event(
                sid=sid_s,
                tool_name=t_low,
                attempted_duplicate=True,
                intervened=True,
                action="deny_pre_tool",
                path=str(ev.get("rel_path") or raw_p),
                requested_range=f"L{rs}-L{re_ln}",
                covered_ranges=ev.get("covered_ranges") or (),
                uncovered_ranges=[],
                pack_hash=str(ev.get("pack_hash") or ""),
                workspace=workspace,
                data_dir=ddir,
            )
        reason = (
            f"[FrostByte Anti-Re-Read] Blocked duplicate `{t_low}` on {ev.get('rel_path') or raw_p} "
            f"(requested L{rs}-L{re_ln}; already delivered verbatim in active Head-Shot context at {cov}, "
            "unchanged SHA-256, ReadTracker credited). Reuse the verbatim excerpt already in context above "
            "or request uncovered lines outside that range."
        )
        return {"action": "deny", "reason": reason}

    if status == "partial_overlap" and t_low in {"view_file", "read_file", "sqz_read_file"}:
        uncov = list(ev.get("uncovered_ranges") or ())
        if len(uncov) == 1:
            u_s, u_e = uncov[0]
            cov_ov = _fmt_ranges(ev.get("covered_overlapping") or ())
            ow: dict[str, Any] = (
                {"offset": u_s, "limit": u_e - u_s + 1}
                if t_low == "sqz_read_file"
                else {"StartLine": u_s, "EndLine": u_e}
            )
            append_anti_reread_event(
                sid=sid_s,
                tool_name=t_low,
                attempted_duplicate=True,
                intervened=True,
                action="narrow_pre_tool",
                path=str(ev.get("rel_path") or raw_p),
                requested_range=f"L{rs}-L{re_ln}",
                covered_ranges=ev.get("covered_ranges") or (),
                uncovered_ranges=uncov,
                legitimate_reread_reason="partial_overlap",
                pack_hash=str(ev.get("pack_hash") or ""),
                workspace=workspace,
                data_dir=ddir,
            )
            return {
                "action": "overwrite",
                "overwrite": ow,
                "reason": (
                    f"[FrostByte Anti-Re-Read] Narrowed `{t_low}` to uncovered lines L{u_s}-L{u_e} "
                    f"({cov_ov} already delivered verbatim in active Head-Shot context)."
                ),
            }

    if ev.get("invalidation_reason") or ev.get("reason") in ("user_requested_reread", "context_compacted", "content_changed"):
        append_anti_reread_event(
            sid=sid_s,
            tool_name=t_low,
            attempted_duplicate=False,
            intervened=False,
            action="allow_legitimate",
            path=str(ev.get("rel_path") or raw_p),
            requested_range=f"L{rs}-L{re_ln}" if rs > 0 else "",
            legitimate_reread_reason=str(ev.get("reason") or ""),
            invalidation_reason=str(ev.get("invalidation_reason") or ""),
            pack_hash=str(ev.get("pack_hash") or ""),
            workspace=workspace,
            data_dir=ddir,
        )
    return {"action": "allow"}


def is_duplicate_delivered_read_call(
    *,
    sid: str,
    tool_name: str,
    args: Mapping[str, Any] | None,
    workspace: Path | str | None = None,
    data_dir: Path | str | None = None,
) -> tuple[bool, str]:
    """Return ``(is_full_duplicate, detail)`` so usage telemetry never counts duplicate target reads as savings."""
    t_low = str(tool_name or "").strip().strip("\"'").rsplit("__", 1)[-1].rsplit(":", 1)[-1].strip().strip("\"'").lower()
    if t_low not in ALL_ANTI_REREAD_TOOLS or not isinstance(args, Mapping) or not str(sid or "").strip():
        return False, ""
    ddir = _resolve_data_dir(data_dir)
    if t_low in _SLICE_READ_TOOLS:
        reqs = args.get("requests")
        if not isinstance(reqs, Sequence) or isinstance(reqs, (str, bytes)) or not reqs:
            return False, ""
        saw_any = False
        for item in reqs[:25]:
            if not isinstance(item, Mapping):
                continue
            saw_any = True
            if item.get("source_id") is not None:
                return False, ""
            raw_p = str(item.get("path") or "").strip()
            p_obj = _resolve_tool_path(raw_p, workspace) if raw_p else None
            if p_obj is None:
                return False, ""
            derived = bool(
                item.get("outline")
                or item.get("skeleton")
                or item.get("signatures_only")
                or item.get("bundle")
                or item.get("query")
                or item.get("include_info")
                or (item.get("include_body") is False)
            )
            ev = evaluate_read_request_against_delivered(
                sid=sid,
                path=p_obj,
                start_line=item.get("start_line"),
                end_line=item.get("end_line"),
                max_lines=item.get("max_lines"),
                symbol=str(item.get("symbol") or ""),
                derived_view=derived,
                data_dir=ddir,
            )
            if ev.get("status") != "full_duplicate":
                return False, ""
        return (True, "duplicate_delivered_read") if saw_any else (False, "")

    raw_p = str(
        args.get("AbsolutePath")
        or args.get("Path")
        or args.get("path")
        or args.get("file_path")
        or args.get("File")
        or ""
    ).strip()
    sym_q = str(args.get("NodePath") or args.get("symbol") or args.get("qualified_name") or "").strip()
    p_obj = _resolve_tool_path(raw_p, workspace) if raw_p else None
    if p_obj is None:
        return False, ""
    s_val = args.get("StartLine") if args.get("StartLine") is not None else args.get("start_line")
    e_val = args.get("EndLine") if args.get("EndLine") is not None else args.get("end_line")
    ml_val = args.get("limit") if t_low == "sqz_read_file" else None
    if t_low == "sqz_read_file":
        s_val = args.get("offset", 1)
    ev = evaluate_read_request_against_delivered(
        sid=sid,
        path=p_obj,
        start_line=s_val if isinstance(s_val, int) and not isinstance(s_val, bool) else None,
        end_line=e_val if isinstance(e_val, int) and not isinstance(e_val, bool) else None,
        max_lines=ml_val if isinstance(ml_val, int) and not isinstance(ml_val, bool) else None,
        symbol=sym_q if t_low in _SYMBOL_READ_TOOLS else "",
        derived_view=False,
        data_dir=ddir,
    )
    if ev.get("status") == "full_duplicate":
        return True, "duplicate_delivered_read"
    return False, ""
