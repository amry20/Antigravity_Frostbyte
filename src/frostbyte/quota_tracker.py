"""QuotaTracker: extract and merge rolling 5h/1w Antigravity quota state."""

from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .collab_blackboard import file_flock
from .state_store import append_jsonl, atomic_write_json, read_json_dict, read_jsonl

QUOTA_STATE_FILENAME = "quota_state.json"
QUOTA_AUTH_FILENAME = "quota_auth.json"
QUOTA_HISTORY_FILENAME = "quota_history.jsonl"

CODEX_QUOTA_STATE_FILENAME = "codex_quota_state.json"
CODEX_QUOTA_AUTH_FILENAME = "codex_quota_auth.json"
CODEX_QUOTA_HISTORY_FILENAME = "codex_quota_history.jsonl"

_QUOTA_5H_RE = re.compile(r"(?i)(?:\b5\s*h(?:our)?s?\b|five[-_\s]?hour|short[-_\s]?term|\bsession\b)")
_QUOTA_1W_RE = re.compile(r"(?i)(?:\b1\s*w(?:eek)?\b|\b7\s*d(?:ay)?s?\b|weekly|long[-_\s]?term)")


def default_quota_state() -> dict[str, Any]:
    return {
        "updated_at": "",
        "sources_seen": [],
        "tier": {
            "id": "",
            "name": "",
            "description": "",
            "project": "",
            "credits_remaining": None,
            "credits": [],
        },
        "five_hour": {
            "available": False,
            "remaining_pct": None,
            "used_pct": None,
            "reset_at": "",
            "label": "5-Hour Tier",
            "description": "",
            "source": "",
            "buckets": [],
        },
        "one_week": {
            "available": False,
            "remaining_pct": None,
            "used_pct": None,
            "reset_at": "",
            "label": "1-Week Tier",
            "description": "",
            "source": "",
            "buckets": [],
        },
        "groups": [],
        "groups_updated_at": "",
        "models": [],
        "models_updated_at": "",
    }


def _safe_read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        raw = read_json_dict(path)
    except (OSError, ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _sanitize_quota_state(raw: Any) -> dict[str, Any]:
    state = default_quota_state()
    if not isinstance(raw, dict):
        return state

    for key in ("updated_at", "groups_updated_at", "models_updated_at"):
        val = raw.get(key)
        if isinstance(val, str):
            state[key] = val

    sources = raw.get("sources_seen")
    if isinstance(sources, list):
        state["sources_seen"] = [s for s in sources if isinstance(s, str) and s]

    raw_tier = raw.get("tier")
    if isinstance(raw_tier, dict):
        tier = dict(state["tier"])
        for tk in ("id", "name", "description", "project"):
            tv = raw_tier.get(tk)
            if isinstance(tv, str):
                tier[tk] = tv
        cr = raw_tier.get("credits_remaining")
        if cr is None:
            tier["credits_remaining"] = None
        elif isinstance(cr, (int, float)) and not isinstance(cr, bool) and math.isfinite(float(cr)):
            tier["credits_remaining"] = cr
        if isinstance(raw_tier.get("credits"), list):
            tier["credits"] = [dict(c) for c in raw_tier["credits"] if isinstance(c, dict)]
        state["tier"] = tier

    for wk in ("five_hour", "one_week"):
        raw_w = raw.get(wk)
        if isinstance(raw_w, dict):
            w = dict(state[wk])
            if isinstance(raw_w.get("available"), bool):
                w["available"] = raw_w["available"]
            for pct_key in ("remaining_pct", "used_pct"):
                if pct_key in raw_w:
                    pv = raw_w[pct_key]
                    if pv is None:
                        w[pct_key] = None
                    else:
                        fval = _to_float_or_none(pv)
                        if fval is not None and 0.0 <= fval <= 100.0:
                            w[pct_key] = fval
            for sk in ("reset_at", "label", "description", "source"):
                sv = raw_w.get(sk)
                if isinstance(sv, str):
                    w[sk] = sv
            if isinstance(raw_w.get("buckets"), list):
                w["buckets"] = [dict(b) for b in raw_w["buckets"] if isinstance(b, dict)]
            state[wk] = w

    raw_groups = raw.get("groups")
    if isinstance(raw_groups, list):
        clean_groups: list[dict[str, Any]] = []
        for grp in raw_groups:
            if not isinstance(grp, dict):
                continue
            grp_copy = dict(grp)
            if "buckets" in grp_copy:
                if isinstance(grp_copy["buckets"], list):
                    grp_copy["buckets"] = [dict(b) for b in grp_copy["buckets"] if isinstance(b, dict)]
                else:
                    grp_copy["buckets"] = []
            clean_groups.append(grp_copy)
        state["groups"] = clean_groups

    raw_models = raw.get("models")
    if isinstance(raw_models, list):
        state["models"] = [dict(m) for m in raw_models if isinstance(m, dict)]

    return state


def load_quota_state(
    mitm_dir: Path,
    *,
    state_filename: str = QUOTA_STATE_FILENAME,
) -> dict[str, Any]:
    try:
        path = Path(mitm_dir) / state_filename
    except (TypeError, ValueError):
        return default_quota_state()
    raw = _safe_read_json_dict(path)
    return _sanitize_quota_state(raw)


def save_quota_state(
    mitm_dir: Path,
    state: dict[str, Any],
    *,
    state_filename: str = QUOTA_STATE_FILENAME,
    history_filename: str = QUOTA_HISTORY_FILENAME,
) -> dict[str, Any]:
    atomic_write_json(mitm_dir / state_filename, state, indent=2)
    record_quota_history(mitm_dir, state, history_filename=history_filename)
    return state


def _parse_rfc3339(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_remaining_fraction(obj: Any) -> float | None:
    if not isinstance(obj, dict):
        return None
    candidates: list[Any] = [obj.get("remainingFraction")]
    rem = obj.get("remaining")
    if isinstance(rem, dict):
        candidates.append(rem.get("remainingFraction"))
        candidates.append(rem.get("value"))
    elif isinstance(rem, (int, float)):
        candidates.append(rem)
    qi = obj.get("quotaInfo")
    if isinstance(qi, dict):
        candidates.append(qi.get("remainingFraction"))
    for val in candidates:
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            frac = float(val)
            if 0.0 <= frac <= 1.0:
                return frac
            if 1.0 < frac <= 100.0:
                return frac / 100.0
    return None


def _classify_quota_window(
    *,
    label: str = "",
    bucket_id: str = "",
    description: str = "",
    reset_at: str = "",
    now_dt: datetime,
) -> str:
    # Identity is authoritative. Descriptions include countdowns such as
    # "weekly limit ... refresh in 4 days, 5 hours", not window durations.
    for text in (bucket_id, label, description):
        if _QUOTA_1W_RE.search(text):
            return "1w"
        if _QUOTA_5H_RE.search(text):
            return "5h"
    reset_dt = _parse_rfc3339(reset_at)
    if reset_dt is not None:
        delta_hours = (reset_dt - now_dt).total_seconds() / 3600.0
        if 0.0 < delta_hours <= 6.5:
            return "5h"
        if 6.5 < delta_hours <= 192.0:
            return "1w"
    return "other"


def _normalize_bucket(
    raw_bucket: dict[str, Any],
    *,
    group_name: str = "",
    source: str = "",
    now_dt: datetime,
) -> dict[str, Any] | None:
    frac = _extract_remaining_fraction(raw_bucket)
    reset_at = str(
        raw_bucket.get("resetTime")
        or (raw_bucket.get("quotaInfo") or {}).get("resetTime")
        or ""
    ).strip()
    bucket_id = str(raw_bucket.get("bucketId") or raw_bucket.get("id") or "").strip()
    display_name = str(
        raw_bucket.get("displayName") or raw_bucket.get("label") or bucket_id or group_name
    ).strip()
    description = str(raw_bucket.get("description") or "").strip()
    disabled = bool(raw_bucket.get("disabled"))
    if frac is None and not reset_at:
        return None
    rem_pct = round(max(0.0, min(100.0, frac * 100.0)), 1) if frac is not None else None
    used_pct = round(100.0 - rem_pct, 1) if rem_pct is not None else None
    window = _classify_quota_window(
        label=f"{group_name} {display_name}".strip(),
        bucket_id=bucket_id,
        description=description,
        reset_at=reset_at,
        now_dt=now_dt,
    )
    return {
        "bucket_id": bucket_id,
        "display_name": display_name or "Quota",
        "group_name": group_name,
        "remaining_pct": rem_pct,
        "used_pct": used_pct,
        "reset_at": reset_at,
        "description": description,
        "disabled": disabled,
        "window": window,
        "source": source,
    }


def _extract_credits_list(container: Any) -> list[dict[str, Any]]:
    if not isinstance(container, dict):
        return []
    raw_credits = container.get("availableCredits")
    if isinstance(raw_credits, (int, float)) and not isinstance(raw_credits, bool):
        return [{"type": "AI_CREDITS", "amount": float(raw_credits)}]
    if not isinstance(raw_credits, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_credits:
        if not isinstance(item, dict):
            continue
        amt = item.get("creditAmount")
        if amt is None:
            amt = item.get("amount")
        if amt is None:
            amt = item.get("remaining")
        try:
            num = float(amt) if amt is not None else None
        except (TypeError, ValueError):
            num = None
        out.append({
            "type": str(item.get("creditType") or item.get("type") or "AI_CREDITS"),
            "amount": num,
            "minimum": item.get("minimumCreditAmountForUsage"),
        })
    return out


def extract_antigravity_quota(
    endpoint: str,
    payload: Any,
    *,
    now_ts: datetime | None = None,
) -> dict[str, Any]:
    """Extract normalized Antigravity quota, reset windows, and tier info from CloudCode responses."""
    now_dt = (now_ts or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ep_lower = (endpoint or "").lower()
    ep_short = endpoint.split(":")[-1].split("/")[-1].split("?")[0] if endpoint else "unknown"
    result: dict[str, Any] = {
        "source": ep_short,
        "captured_at": now_dt.isoformat(),
    }
    if not isinstance(payload, dict):
        return result

    body = payload.get("response") if isinstance(payload.get("response"), dict) else payload

    if "retrieveuserquotasummary" in ep_lower or isinstance(body.get("groups"), list) or isinstance(body.get("buckets"), list):
        groups_out: list[dict[str, Any]] = []
        raw_groups = body.get("groups")
        if isinstance(raw_groups, list):
            for g in raw_groups:
                if not isinstance(g, dict):
                    continue
                g_name = str(g.get("displayName") or g.get("name") or "").strip()
                buckets_out: list[dict[str, Any]] = []
                for b in g.get("buckets") or []:
                    if isinstance(b, dict):
                        nb = _normalize_bucket(b, group_name=g_name, source=ep_short, now_dt=now_dt)
                        if nb is not None:
                            buckets_out.append(nb)
                if buckets_out or g_name:
                    groups_out.append({"display_name": g_name, "buckets": buckets_out})
        elif isinstance(body.get("buckets"), list):
            buckets_out = []
            for b in body["buckets"]:
                if isinstance(b, dict):
                    nb = _normalize_bucket(b, group_name="", source=ep_short, now_dt=now_dt)
                    if nb is not None:
                        buckets_out.append(nb)
            if buckets_out:
                groups_out.append({"display_name": "Quota", "buckets": buckets_out})
        if groups_out:
            result["groups"] = groups_out

    if "fetchavailablemodels" in ep_lower or isinstance(body.get("models"), (dict, list)):
        models_out: list[dict[str, Any]] = []
        raw_models = body.get("models")
        items: list[tuple[str, dict[str, Any]]] = []
        if isinstance(raw_models, dict):
            items = [(str(k), v) for k, v in raw_models.items() if isinstance(v, dict)]
        elif isinstance(raw_models, list):
            items = [
                (str(v.get("model") or v.get("modelId") or v.get("name") or idx), v)
                for idx, v in enumerate(raw_models)
                if isinstance(v, dict)
            ]
        for model_id, m in items:
            if m.get("disabled"):
                continue
            qi = m.get("quotaInfo")
            if not isinstance(qi, dict):
                continue
            frac = _extract_remaining_fraction(qi)
            reset_at = str(qi.get("resetTime") or "").strip()
            if frac is None and not reset_at:
                continue
            label = str(m.get("displayName") or m.get("label") or model_id).strip()
            rem_pct = round(max(0.0, min(100.0, frac * 100.0)), 1) if frac is not None else None
            used_pct = round(100.0 - rem_pct, 1) if rem_pct is not None else None
            window = _classify_quota_window(
                label=label,
                bucket_id=model_id,
                description=str(m.get("tagDescription") or m.get("tagTitle") or ""),
                reset_at=reset_at,
                now_dt=now_dt,
            )
            models_out.append({
                "model_id": model_id,
                "display_name": label,
                "remaining_pct": rem_pct,
                "used_pct": used_pct,
                "reset_at": reset_at,
                "window": window,
                "source": ep_short,
            })
        if models_out:
            models_out.sort(
                key=lambda x: (
                    x["remaining_pct"] if x["remaining_pct"] is not None else 999.0,
                    x["display_name"],
                )
            )
            result["models"] = models_out

    if "loadcodeassist" in ep_lower or "paidTier" in body or "currentTier" in body:
        tier_obj = body.get("paidTier") if isinstance(body.get("paidTier"), dict) else body.get("currentTier")
        if isinstance(tier_obj, dict) or body.get("cloudaicompanionProject") or "availableCredits" in body:
            t_dict = tier_obj if isinstance(tier_obj, dict) else {}
            credits = (
                _extract_credits_list(body.get("paidTier"))
                or _extract_credits_list(body.get("currentTier"))
                or _extract_credits_list(body)
            )
            nums = [c["amount"] for c in credits if c.get("amount") is not None]
            result["tier"] = {
                "id": str(t_dict.get("id") or "").strip(),
                "name": str(t_dict.get("name") or t_dict.get("id") or "").strip(),
                "description": str(t_dict.get("description") or "").strip(),
                "project": str(body.get("cloudaicompanionProject") or "").strip(),
                "credits_remaining": round(sum(nums), 2) if nums else None,
                "credits": credits,
            }

    return result


def _summarize_window_meter(
    buckets: list[dict[str, Any]],
    *,
    default_label: str,
) -> dict[str, Any]:
    active = [b for b in buckets if not b.get("disabled") and b.get("remaining_pct") is not None]
    if not active:
        return {
            "available": False,
            "remaining_pct": None,
            "used_pct": None,
            "reset_at": "",
            "label": default_label,
            "description": "",
            "source": "",
            "buckets": [],
        }
    tightest = min(active, key=lambda b: float(b["remaining_pct"]))
    rem_pct = float(tightest["remaining_pct"])
    grp = str(tightest.get("group_name") or "").strip()
    disp = str(tightest.get("display_name") or default_label).strip()
    lbl = f"{grp} · {disp}" if (grp and grp.lower() not in disp.lower()) else disp
    return {
        "available": True,
        "remaining_pct": rem_pct,
        "used_pct": round(max(0.0, 100.0 - rem_pct), 1),
        "reset_at": str(tightest.get("reset_at") or ""),
        "label": lbl,
        "description": str(tightest.get("description") or ""),
        "source": str(tightest.get("source") or ""),
        "buckets": active[:12],
    }


def merge_quota_state(
    existing: dict[str, Any] | None,
    update: dict[str, Any],
    *,
    now_ts: datetime | None = None,
) -> dict[str, Any]:
    """Merge an endpoint quota capture into persisted quota_state and recompute 5h/1w meters."""
    state = _sanitize_quota_state(existing)

    now_dt = (now_ts or datetime.now(timezone.utc)).astimezone(timezone.utc)
    captured_at = str(update.get("captured_at") or now_dt.isoformat())
    state["updated_at"] = captured_at
    src = str(update.get("source") or "").strip()
    if src:
        seen = [str(s) for s in state.get("sources_seen", []) if s != src]
        seen.append(src)
        state["sources_seen"] = seen[-8:]

    if isinstance(update.get("tier"), dict):
        tier = dict(state["tier"])
        for k, v in update["tier"].items():
            if v not in ("", None, []):
                tier[k] = v
        state["tier"] = tier
    if isinstance(update.get("groups"), list):
        state["groups"] = update["groups"]
        state["groups_updated_at"] = captured_at
    if isinstance(update.get("models"), list):
        state["models"] = update["models"]
        state["models_updated_at"] = captured_at

    # Reclassify all known buckets/models at current timestamp so reset windows stay fresh
    group_buckets: list[dict[str, Any]] = []
    for grp in state.get("groups", []):
        if not isinstance(grp, dict):
            continue
        for b in grp.get("buckets") or []:
            if isinstance(b, dict):
                b_copy = dict(b)
                if not b_copy.get("window_locked"):
                    classified = _classify_quota_window(
                        label=f"{b_copy.get('group_name', '')} {b_copy.get('display_name', '')}".strip(),
                        bucket_id=str(b_copy.get("bucket_id") or ""),
                        description=str(b_copy.get("description") or ""),
                        reset_at=str(b_copy.get("reset_at") or ""),
                        now_dt=now_dt,
                    )
                    if classified != "other" or not b_copy.get("window"):
                        b_copy["window"] = classified
                group_buckets.append(b_copy)

    model_buckets: list[dict[str, Any]] = []
    for m in state.get("models", []):
        if not isinstance(m, dict):
            continue
        classified = _classify_quota_window(
            label=str(m.get("display_name") or ""),
            bucket_id=str(m.get("model_id") or ""),
            description="",
            reset_at=str(m.get("reset_at") or ""),
            now_dt=now_dt,
        )
        m_copy = {
            "bucket_id": str(m.get("model_id") or ""),
            "display_name": str(m.get("display_name") or m.get("model_id") or ""),
            "group_name": "Models",
            "remaining_pct": m.get("remaining_pct"),
            "used_pct": m.get("used_pct"),
            "reset_at": str(m.get("reset_at") or ""),
            "description": "",
            "disabled": False,
            "window": classified if (classified != "other" or not m.get("window")) else m.get("window"),
            "source": str(m.get("source") or "fetchAvailableModels"),
        }
        model_buckets.append(m_copy)

    # Antigravity exposes independent Gemini and third-party model pools.
    # Keep the overview on Gemini when present; never fill a missing Gemini
    # window with Claude/GPT quota. Retain all pools in the detail lists.
    def is_gemini(bucket: dict[str, Any]) -> bool:
        return any("gemini" in str(bucket.get(key) or "").lower()
                   for key in ("group_name", "display_name", "bucket_id"))

    if any(is_gemini(b) for b in group_buckets + model_buckets):
        group_buckets = [b for b in group_buckets if is_gemini(b)]
        model_buckets = [b for b in model_buckets if is_gemini(b)]

    # retrieveUserQuotaSummary groups are authoritative for the 5h/1w
    # meters. fetchAvailableModels quotaInfo is per-model and partial
    # (e.g. only Claude models carry a 5h bucket while Gemini models
    # carry only the weekly one), so preferring models merely because
    # they were captured later made the 5h meter flip between the
    # Gemini group value and the Claude 100% value. Models are only a
    # fallback when no group bucket exists for the window.
    g_5h = [b for b in group_buckets if b.get("window") == "5h"]
    m_5h = [b for b in model_buckets if b.get("window") == "5h"]
    b_5h = g_5h or m_5h

    g_1w = [b for b in group_buckets if b.get("window") == "1w"]
    m_1w = [b for b in model_buckets if b.get("window") == "1w"]
    b_1w = g_1w or m_1w

    state["five_hour"] = _summarize_window_meter(b_5h, default_label="5-Hour Tier")
    state["one_week"] = _summarize_window_meter(b_1w, default_label="1-Week Tier")
    return state


def load_quota_auth(
    mitm_dir: Path,
    *,
    auth_filename: str = QUOTA_AUTH_FILENAME,
) -> dict[str, Any]:
    try:
        path = Path(mitm_dir) / auth_filename
    except (TypeError, ValueError):
        return {}
    raw = _safe_read_json_dict(path)
    if raw is None:
        return {}
    return raw


def save_quota_auth(
    mitm_dir: Path,
    auth_patch: dict[str, Any],
    *,
    auth_filename: str = QUOTA_AUTH_FILENAME,
    extra_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    existing = load_quota_auth(mitm_dir, auth_filename=auth_filename)
    merged = dict(existing)
    keys = ("host", "authorization", "project", "user_agent", "x_goog_api_client", *extra_keys)
    for k in keys:
        val = auth_patch.get(k)
        if isinstance(val, str) and val.strip():
            merged[k] = val.strip()
    if isinstance(auth_patch.get("endpoints"), dict):
        eps = dict(existing.get("endpoints") or {})
        for ek, ev in auth_patch["endpoints"].items():
            if isinstance(ek, str) and isinstance(ev, str) and ev.strip():
                eps[ek] = ev.strip()
        merged["endpoints"] = eps
    merged["updated_at"] = datetime.now(timezone.utc).isoformat()
    atomic_write_json(mitm_dir / auth_filename, merged, indent=2)
    return merged


def is_quota_stale(quota_state: dict[str, Any] | None, *, max_age_seconds: float = 60.0) -> bool:
    if not isinstance(quota_state, dict):
        return True
    dt = _parse_rfc3339(quota_state.get("updated_at"))
    if dt is None:
        return True
    age = (datetime.now(timezone.utc) - dt).total_seconds()
    return age >= max_age_seconds


def refresh_antigravity_quota(
    mitm_dir: Path,
    *,
    timeout: float = 6.0,
    opener: Any = None,
) -> dict[str, Any]:
    """Actively query CloudCode quota endpoints using cached MITM auth context."""
    auth = load_quota_auth(mitm_dir)
    host = str(auth.get("host") or "").strip()
    authorization = str(auth.get("authorization") or "").strip()
    if not host or not authorization:
        return {
            "ok": False,
            "reason": "no_auth",
            "error": "No captured auth context yet; send a request in IDE first.",
        }

    state = load_quota_state(mitm_dir)
    tier_project = str((state.get("tier") or {}).get("project") or "").strip()
    project = str(auth.get("project") or tier_project or "").strip()

    endpoints_map = auth.get("endpoints") if isinstance(auth.get("endpoints"), dict) else {}
    candidate_paths: list[str] = []
    for key, default_path in (
        ("retrieveUserQuotaSummary", "/v1internal:retrieveUserQuotaSummary"),
        ("fetchAvailableModels", "/v1internal:fetchAvailableModels"),
    ):
        p = str(endpoints_map.get(key) or default_path).strip()
        if not p.startswith("/"):
            p = "/" + p
        if p not in candidate_paths:
            candidate_paths.append(p)

    req_payload = {"project": project} if project else {}
    req_bytes = json.dumps(req_payload).encode("utf-8")
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Authorization": authorization,
    }
    if auth.get("user_agent"):
        headers["User-Agent"] = str(auth["user_agent"])
    if auth.get("x_goog_api_client"):
        headers["x-goog-api-client"] = str(auth["x_goog_api_client"])

    http_opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    refreshed: list[str] = []
    last_error = ""
    any_updated = False

    for ep_path in candidate_paths:
        url = f"https://{host}{ep_path}"
        req = urllib.request.Request(url, data=req_bytes, headers=headers, method="POST")
        try:
            with http_opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code} from {ep_path}"
            continue
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            continue

        if status < 200 or status >= 300:
            last_error = f"HTTP {status} from {ep_path}"
            continue

        try:
            data = json.loads(raw)
        except ValueError:
            last_error = f"Invalid JSON from {ep_path}"
            continue

        if not isinstance(data, dict):
            continue

        extracted = extract_antigravity_quota(ep_path, data)
        if extracted:
            state = merge_quota_state(state, extracted)
            any_updated = True
            refreshed.append(ep_path)

    if any_updated:
        save_quota_state(mitm_dir, state)
        return {
            "ok": True,
            "quota": state,
            "refreshed_endpoints": refreshed,
        }

    return {
        "ok": False,
        "reason": "upstream_failed",
        "error": last_error or "Quota endpoints returned no quota data.",
    }


def _to_float_or_none(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        fval = float(val)
        if not math.isfinite(fval):
            return None
        return round(fval, 1)
    return None


def record_quota_history(
    mitm_dir: Path,
    state: dict[str, Any],
    *,
    min_interval_seconds: float = 300.0,
    history_filename: str = QUOTA_HISTORY_FILENAME,
) -> bool:
    """Persist a quota snapshot to quota_history.jsonl so trends survive restarts."""
    if not isinstance(state, dict):
        return False
    fh = state.get("five_hour") if isinstance(state.get("five_hour"), dict) else {}
    ow = state.get("one_week") if isinstance(state.get("one_week"), dict) else {}
    tier = state.get("tier") if isinstance(state.get("tier"), dict) else {}

    fh_rem = _to_float_or_none(fh.get("remaining_pct"))
    ow_rem = _to_float_or_none(ow.get("remaining_pct"))
    if fh_rem is None and ow_rem is None:
        return False

    ts_str = str(state.get("updated_at") or "").strip() or datetime.now(timezone.utc).isoformat()
    entry = {
        "ts": ts_str,
        "five_hour_rem": fh_rem,
        "five_hour_used": _to_float_or_none(fh.get("used_pct")),
        "five_hour_reset": str(fh.get("reset_at") or "").strip(),
        "one_week_rem": ow_rem,
        "one_week_used": _to_float_or_none(ow.get("used_pct")),
        "one_week_reset": str(ow.get("reset_at") or "").strip(),
        "credits_remaining": _to_float_or_none(tier.get("credits_remaining")),
    }

    hist_path = mitm_dir / history_filename
    recent = read_jsonl(hist_path, limit=1)
    if recent:
        last = recent[-1]
        same_vals = (
            last.get("five_hour_rem") == entry["five_hour_rem"]
            and last.get("five_hour_reset") == entry["five_hour_reset"]
            and last.get("one_week_rem") == entry["one_week_rem"]
            and last.get("one_week_reset") == entry["one_week_reset"]
            and last.get("credits_remaining") == entry["credits_remaining"]
        )
        if same_vals:
            last_dt = _parse_rfc3339(last.get("ts"))
            cur_dt = _parse_rfc3339(ts_str)
            if last_dt is not None and cur_dt is not None:
                if abs((cur_dt - last_dt).total_seconds()) < min_interval_seconds:
                    return False

    append_jsonl(hist_path, entry)
    return True


def load_quota_history(
    mitm_dir: Path,
    *,
    limit: int = 240,
    history_filename: str = QUOTA_HISTORY_FILENAME,
) -> list[dict[str, Any]]:
    try:
        raw = read_jsonl(Path(mitm_dir) / history_filename, limit=limit)
    except (OSError, ValueError, TypeError):
        return []
    parsed: list[tuple[datetime, dict[str, Any]]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        dt = _parse_rfc3339(item.get("ts"))
        if dt is None:
            continue
        parsed.append((dt, item))
    parsed.sort(key=lambda pair: pair[0])
    return [item for _, item in parsed]


def summarize_quota_history(
    history: list[dict[str, Any]],
    current_state: dict[str, Any] | None = None,
    *,
    now_ts: datetime | None = None,
) -> dict[str, Any]:
    """Compute reset-window usage (1h after reset, last 1h, burn rate) & chart points."""
    now_dt = (now_ts or datetime.now(timezone.utc)).astimezone(timezone.utc)
    points: list[dict[str, Any]] = []
    prev_dt: datetime | None = None
    prev_reset = ""
    prev_fh_rem: float | None = None

    for item in history:
        dt = _parse_rfc3339(item.get("ts"))
        if dt is None:
            continue
        fh_rem = _to_float_or_none(item.get("five_hour_rem"))
        ow_rem = _to_float_or_none(item.get("one_week_rem"))
        fh_reset = str(item.get("five_hour_reset") or "").strip()
        gap_min = round((dt - prev_dt).total_seconds() / 60.0, 1) if prev_dt is not None else 0.0
        is_reset = False
        if prev_dt is not None:
            if fh_reset and prev_reset and fh_reset != prev_reset:
                is_reset = True
            elif fh_rem is not None and prev_fh_rem is not None and (fh_rem - prev_fh_rem) >= 5.0:
                is_reset = True
        points.append({
            "ts": dt.isoformat(),
            "five_hour_rem": fh_rem,
            "five_hour_used": _to_float_or_none(item.get("five_hour_used")),
            "five_hour_reset": fh_reset,
            "one_week_rem": ow_rem,
            "one_week_used": _to_float_or_none(item.get("one_week_used")),
            "gap_minutes": gap_min,
            "is_reset": is_reset,
        })
        prev_dt = dt
        if fh_reset:
            prev_reset = fh_reset
        if fh_rem is not None:
            prev_fh_rem = fh_rem

    cur_fh = (current_state or {}).get("five_hour") if isinstance(current_state, dict) else {}
    cur_fh = cur_fh if isinstance(cur_fh, dict) else {}
    cur_rem = _to_float_or_none(cur_fh.get("remaining_pct"))
    if cur_rem is None and points:
        cur_rem = points[-1]["five_hour_rem"]
    cur_reset_str = str(cur_fh.get("reset_at") or "").strip()
    if not cur_reset_str and points:
        cur_reset_str = str(points[-1].get("five_hour_reset") or "").strip()
    cur_reset_dt = _parse_rfc3339(cur_reset_str)

    window_start: datetime | None = None
    if cur_reset_dt is not None:
        window_start = cur_reset_dt - timedelta(hours=5)
    else:
        for pt in reversed(points):
            if pt.get("is_reset"):
                window_start = _parse_rfc3339(pt["ts"])
                break
        if window_start is None and points:
            window_start = _parse_rfc3339(points[0]["ts"])

    window_points: list[tuple[datetime, dict[str, Any]]] = []
    for pt in points:
        dt = _parse_rfc3339(pt["ts"])
        if dt is None or pt["five_hour_rem"] is None:
            continue
        if window_start is None or dt >= window_start - timedelta(seconds=60):
            if cur_reset_str and pt["five_hour_reset"] and pt["five_hour_reset"] != cur_reset_str:
                continue
            window_points.append((dt, pt))

    first_hour_info: dict[str, Any] = {
        "available": False,
        "used_pct": None,
        "window_start": window_start.isoformat() if window_start else "",
        "ongoing": False,
        "elapsed_minutes": None,
    }
    since_reset_info: dict[str, Any] = {
        "available": False,
        "elapsed_minutes": None,
        "used_pct": None,
        "burn_rate_per_hour": None,
        "projected_empty_minutes": None,
        "safe_before_reset": None,
    }

    if window_start is not None:
        one_hr_end = window_start + timedelta(hours=1)
        in_first_hr = [(dt, pt) for dt, pt in window_points if dt <= one_hr_end]
        elapsed_since_start_min = max(0.0, (now_dt - window_start).total_seconds() / 60.0)
        if in_first_hr:
            first_rem = in_first_hr[0][1]["five_hour_rem"]
            last_rem_1h = in_first_hr[-1][1]["five_hour_rem"]
            baseline_rem = 100.0 if cur_reset_dt is not None else float(first_rem)
            used_1h = round(max(0.0, baseline_rem - float(last_rem_1h)), 1)
            first_hour_info = {
                "available": True,
                "used_pct": used_1h,
                "window_start": window_start.isoformat(),
                "ongoing": now_dt < one_hr_end,
                "elapsed_minutes": round(min(60.0, elapsed_since_start_min), 1),
            }
        elif cur_rem is not None and elapsed_since_start_min <= 60.0:
            first_hour_info = {
                "available": True,
                "used_pct": round(max(0.0, 100.0 - float(cur_rem)), 1),
                "window_start": window_start.isoformat(),
                "ongoing": True,
                "elapsed_minutes": round(elapsed_since_start_min, 1),
            }

        if cur_rem is not None:
            total_used = round(max(0.0, 100.0 - float(cur_rem)), 1)
            elapsed_hrs = elapsed_since_start_min / 60.0
            burn = round(total_used / elapsed_hrs, 1) if elapsed_hrs >= 0.05 else None
            proj_empty_min: float | None = None
            safe_before_reset: bool | None = None
            if burn is not None and burn > 0.0:
                proj_empty_min = round((float(cur_rem) / burn) * 60.0, 1)
                if cur_reset_dt is not None:
                    rem_to_reset_min = max(0.0, (cur_reset_dt - now_dt).total_seconds() / 60.0)
                    safe_before_reset = proj_empty_min >= rem_to_reset_min
            elif burn == 0.0 and cur_reset_dt is not None:
                safe_before_reset = True

            since_reset_info = {
                "available": True,
                "elapsed_minutes": round(elapsed_since_start_min, 1),
                "used_pct": total_used,
                "burn_rate_per_hour": burn,
                "projected_empty_minutes": proj_empty_min,
                "safe_before_reset": safe_before_reset,
            }

    last_1h_used: float | None = None
    if cur_rem is not None and len(window_points) >= 1:
        target_dt = now_dt - timedelta(hours=1)
        candidates = [
            (abs((dt - target_dt).total_seconds()), dt, pt)
            for dt, pt in window_points
            if (now_dt - dt).total_seconds() >= 180.0 and (now_dt - dt).total_seconds() <= 5400.0
        ]
        if candidates:
            candidates.sort(key=lambda x: x[0])
            ref_rem = float(candidates[0][2]["five_hour_rem"])
            last_1h_used = round(max(0.0, ref_rem - float(cur_rem)), 1)

    return {
        "count": len(points),
        "points": points,
        "first_hour_after_reset": first_hour_info,
        "last_1h_used_pct": last_1h_used,
        "since_reset": since_reset_info,
    }


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _format_codex_plan_name(plan_type: str) -> str:
    raw = plan_type.strip().lower()
    if not raw:
        return ""
    known = {
        "free": "ChatGPT Free",
        "plus": "ChatGPT Plus",
        "pro": "ChatGPT Pro",
        "team": "ChatGPT Team",
        "business": "ChatGPT Business",
        "enterprise": "ChatGPT Enterprise",
        "edu": "ChatGPT Edu",
        "go": "ChatGPT Go",
    }
    if raw in known:
        return known[raw]
    return f"Codex ({plan_type.strip()})"


def _normalize_codex_reset_at(
    reset_at_val: Any,
    reset_after_val: Any,
    *,
    now_dt: datetime,
) -> str:
    epoch = _coerce_float(reset_at_val)
    if epoch is not None and epoch > 1_000_000_000:
        try:
            return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            pass
    if isinstance(reset_at_val, str) and reset_at_val.strip():
        parsed = _parse_rfc3339(reset_at_val)
        if parsed is not None:
            return parsed.isoformat()
    after_sec = _coerce_float(reset_after_val)
    if after_sec is not None and after_sec >= 0:
        return (now_dt + timedelta(seconds=after_sec)).isoformat()
    return ""


def _classify_codex_window(
    *,
    window_seconds: float | None,
    slot_name: str,
) -> str:
    if window_seconds is not None and window_seconds > 0:
        if window_seconds <= 21600.0:
            return "5h"
        if window_seconds >= 172800.0:
            return "1w"
        return "other"
    if slot_name == "primary":
        return "5h"
    if slot_name == "secondary":
        return "1w"
    return "other"


def _build_codex_window_bucket(
    raw_win: dict[str, Any],
    *,
    group_name: str,
    slot_name: str,
    source: str,
    now_dt: datetime,
    force_window: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(raw_win, dict):
        return None
    used_raw = _coerce_float(
        raw_win.get("used_percent")
        if raw_win.get("used_percent") is not None
        else raw_win.get("usedPercent")
    )
    if used_raw is None:
        return None
    used_pct = round(max(0.0, min(100.0, used_raw)), 1)
    rem_pct = round(max(0.0, min(100.0, 100.0 - used_pct)), 1)

    win_sec = _coerce_float(
        raw_win.get("limit_window_seconds")
        if raw_win.get("limit_window_seconds") is not None
        else raw_win.get("limitWindowSeconds")
    )
    if win_sec is None:
        mins = _coerce_float(
            raw_win.get("window_minutes")
            if raw_win.get("window_minutes") is not None
            else raw_win.get("windowDurationMins")
        )
        if mins is not None:
            win_sec = mins * 60.0

    reset_at = _normalize_codex_reset_at(
        raw_win.get("reset_at") if raw_win.get("reset_at") is not None else raw_win.get("resetsAt"),
        raw_win.get("reset_after_seconds")
        if raw_win.get("reset_after_seconds") is not None
        else raw_win.get("resetAfterSeconds"),
        now_dt=now_dt,
    )
    window = force_window or _classify_codex_window(window_seconds=win_sec, slot_name=slot_name)
    if window == "5h":
        disp = "5-Hour Window"
    elif window == "1w":
        disp = "1-Week Window"
    elif win_sec and win_sec > 0:
        hrs = round(win_sec / 3600.0, 1)
        disp = f"{hrs:g}h Window"
    else:
        disp = f"{slot_name.title()} Window"
    return {
        "bucket_id": f"{group_name.lower().replace(' ', '_')}_{slot_name}",
        "display_name": disp,
        "group_name": group_name,
        "remaining_pct": rem_pct,
        "used_pct": used_pct,
        "reset_at": reset_at,
        "description": "",
        "disabled": False,
        "window": window,
        "window_locked": True,
        "source": source,
    }


def _extract_codex_credits(raw_credits: Any) -> dict[str, Any] | None:
    if not isinstance(raw_credits, dict):
        return None
    has_credits = _coerce_bool(
        raw_credits.get("has_credits")
        if raw_credits.get("has_credits") is not None
        else raw_credits.get("hasCredits")
    )
    unlimited = _coerce_bool(raw_credits.get("unlimited"))
    balance = _coerce_float(raw_credits.get("balance"))
    if not has_credits and not unlimited and balance is None:
        return None
    credits_list: list[dict[str, Any]] = []
    if balance is not None:
        credits_list.append({
            "type": "CODEX_CREDITS",
            "amount": round(balance, 2),
        })
    return {
        "credits_remaining": round(balance, 2) if balance is not None else None,
        "credits": credits_list,
        "unlimited": unlimited,
    }


def _extract_codex_headers(
    headers: dict[str, str],
    *,
    ep_short: str,
    now_dt: datetime,
) -> dict[str, Any]:
    lowered = {str(k).lower(): str(v).strip() for k, v in headers.items() if k}
    out: dict[str, Any] = {}
    groups_buckets: list[dict[str, Any]] = []

    for slot in ("primary", "secondary"):
        used = _coerce_float(lowered.get(f"x-codex-{slot}-used-percent"))
        if used is None:
            continue
        raw_win = {
            "used_percent": used,
            "window_minutes": lowered.get(f"x-codex-{slot}-window-minutes"),
            "reset_at": lowered.get(f"x-codex-{slot}-reset-at"),
            "reset_after_seconds": lowered.get(f"x-codex-{slot}-reset-after-seconds"),
        }
        b = _build_codex_window_bucket(
            raw_win,
            group_name="Codex",
            slot_name=slot,
            source=ep_short,
            now_dt=now_dt,
        )
        if b is not None:
            groups_buckets.append(b)

    if groups_buckets:
        out["groups"] = [{"group_name": "Codex", "buckets": groups_buckets}]

    plan_type = lowered.get("x-codex-plan-type", "")
    credits_info = _extract_codex_credits({
        "has_credits": lowered.get("x-codex-credits-has-credits"),
        "unlimited": lowered.get("x-codex-credits-unlimited"),
        "balance": lowered.get("x-codex-credits-balance"),
    })
    if plan_type or credits_info:
        tier: dict[str, Any] = {}
        if plan_type:
            tier["id"] = plan_type
            tier["name"] = _format_codex_plan_name(plan_type)
        if credits_info:
            if credits_info["credits_remaining"] is not None:
                tier["credits_remaining"] = credits_info["credits_remaining"]
            if credits_info["credits"]:
                tier["credits"] = credits_info["credits"]
            if credits_info.get("unlimited"):
                tier["description"] = "Unlimited credits"
        if tier:
            out["tier"] = tier
    return out


def extract_codex_quota(
    endpoint: str,
    body: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    now_ts: datetime | None = None,
) -> dict[str, Any] | None:
    """Normalize Codex/WHAM usage payloads, WebSocket rateLimits, or x-codex-* headers."""
    now_dt = (now_ts or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ep_short = (endpoint or "").strip().split("?")[0].rstrip("/").split("/")[-1] or "codex"
    result: dict[str, Any] = {
        "source": ep_short,
        "captured_at": now_dt.isoformat(),
    }

    groups: list[dict[str, Any]] = []
    models: list[dict[str, Any]] = []
    tier: dict[str, Any] = {}

    if isinstance(body, dict):
        # Support both WHAM REST (/backend-api/wham/usage) and app-server rateLimits objects
        rl = body.get("rate_limit") or body.get("rateLimits")
        if isinstance(rl, dict):
            codex_buckets: list[dict[str, Any]] = []
            for slot, keys in (
                ("primary", ("primary_window", "primary")),
                ("secondary", ("secondary_window", "secondary")),
            ):
                for k in keys:
                    if isinstance(rl.get(k), dict):
                        b = _build_codex_window_bucket(
                            rl[k],
                            group_name="Codex",
                            slot_name=slot,
                            source=ep_short,
                            now_dt=now_dt,
                        )
                        if b is not None:
                            codex_buckets.append(b)
                        break
            if codex_buckets:
                groups.append({"group_name": "Codex", "buckets": codex_buckets})

        cr = body.get("code_review_rate_limit")
        if isinstance(cr, dict):
            cr_buckets: list[dict[str, Any]] = []
            for slot, keys in (
                ("primary", ("primary_window", "primary")),
                ("secondary", ("secondary_window", "secondary")),
            ):
                for k in keys:
                    if isinstance(cr.get(k), dict):
                        b = _build_codex_window_bucket(
                            cr[k],
                            group_name="Code Review",
                            slot_name=slot,
                            source=ep_short,
                            now_dt=now_dt,
                            force_window="code_review",
                        )
                        if b is not None:
                            cr_buckets.append(b)
                        break
            if cr_buckets:
                groups.append({"group_name": "Code Review", "buckets": cr_buckets})

        addl = body.get("additional_rate_limits") or body.get("additionalRateLimits")
        if isinstance(addl, list):
            for entry in addl:
                if not isinstance(entry, dict):
                    continue
                lname = str(
                    entry.get("limit_name")
                    or entry.get("limitName")
                    or entry.get("metered_feature")
                    or "Additional"
                ).strip()
                sub_rl = entry.get("rate_limit") or entry.get("rateLimits")
                if not isinstance(sub_rl, dict):
                    continue
                sub_buckets: list[dict[str, Any]] = []
                for slot, keys in (
                    ("primary", ("primary_window", "primary")),
                    ("secondary", ("secondary_window", "secondary")),
                ):
                    for k in keys:
                        if isinstance(sub_rl.get(k), dict):
                            b = _build_codex_window_bucket(
                                sub_rl[k],
                                group_name=lname,
                                slot_name=slot,
                                source=ep_short,
                                now_dt=now_dt,
                                force_window=f"addl_{slot}",
                            )
                            if b is not None:
                                sub_buckets.append(b)
                                models.append({
                                    "model_id": f"{lname}:{slot}",
                                    "display_name": f"{lname} ({b['display_name']})",
                                    "remaining_pct": b["remaining_pct"],
                                    "used_pct": b["used_pct"],
                                    "reset_at": b["reset_at"],
                                    "window": _classify_codex_window(
                                        window_seconds=_coerce_float(sub_rl[k].get("limit_window_seconds")),
                                        slot_name=slot,
                                    ),
                                    "source": ep_short,
                                })
                            break
                if sub_buckets:
                    groups.append({"group_name": lname, "buckets": sub_buckets})

        plan_type = str(
            body.get("plan_type")
            or body.get("planType")
            or (rl.get("plan_type") if isinstance(rl, dict) else "")
            or (rl.get("planType") if isinstance(rl, dict) else "")
            or ""
        ).strip()
        if not plan_type and isinstance(body.get("accounts"), dict):
            for acc in body["accounts"].values():
                if isinstance(acc, dict):
                    ent = acc.get("entitlement")
                    if isinstance(ent, dict) and ent.get("subscription_plan"):
                        plan_type = str(ent["subscription_plan"]).strip()
                        break
        if plan_type:
            tier["id"] = plan_type
            tier["name"] = _format_codex_plan_name(plan_type)

        acct_id = str(body.get("account_id") or "").strip()
        if acct_id:
            tier["project"] = acct_id

        credits_raw = body.get("credits")
        if credits_raw is None and isinstance(rl, dict):
            credits_raw = rl.get("credits")
        credits_info = _extract_codex_credits(credits_raw)
        if credits_info:
            if credits_info["credits_remaining"] is not None:
                tier["credits_remaining"] = credits_info["credits_remaining"]
            if credits_info["credits"]:
                tier["credits"] = credits_info["credits"]
            if credits_info.get("unlimited"):
                tier["description"] = "Unlimited credits"

    if headers:
        hdr_extracted = _extract_codex_headers(headers, ep_short=ep_short, now_dt=now_dt)
        if not groups and isinstance(hdr_extracted.get("groups"), list):
            groups = hdr_extracted["groups"]
        if isinstance(hdr_extracted.get("tier"), dict):
            for k, v in hdr_extracted["tier"].items():
                if k not in tier and v not in ("", None, []):
                    tier[k] = v

    if groups:
        result["groups"] = groups
    if models:
        result["models"] = models
    if tier:
        result["tier"] = tier

    if len(result) <= 2:
        return None
    return result


def load_codex_quota_state(mitm_dir: Path) -> dict[str, Any]:
    return load_quota_state(mitm_dir, state_filename=CODEX_QUOTA_STATE_FILENAME)


def _codex_quota_lock_path(mitm_dir: Path) -> Path:
    return (mitm_dir / CODEX_QUOTA_STATE_FILENAME).with_suffix(".lock")


def save_codex_quota_state(mitm_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    with file_flock(_codex_quota_lock_path(mitm_dir)):
        current = load_codex_quota_state(mitm_dir)
        current_at = _parse_rfc3339(current.get("updated_at"))
        incoming_at = _parse_rfc3339(state.get("updated_at"))
        if current_at is not None and incoming_at is not None and incoming_at < current_at:
            return current
        return save_quota_state(
            mitm_dir,
            state,
            state_filename=CODEX_QUOTA_STATE_FILENAME,
            history_filename=CODEX_QUOTA_HISTORY_FILENAME,
        )


def load_codex_quota_auth(mitm_dir: Path) -> dict[str, Any]:
    return load_quota_auth(mitm_dir, auth_filename=CODEX_QUOTA_AUTH_FILENAME)


def save_codex_quota_auth(mitm_dir: Path, auth_patch: dict[str, Any]) -> dict[str, Any]:
    return save_quota_auth(
        mitm_dir,
        auth_patch,
        auth_filename=CODEX_QUOTA_AUTH_FILENAME,
        extra_keys=("chatgpt_account_id", "cookie"),
    )


def record_codex_quota_history(
    mitm_dir: Path,
    state: dict[str, Any],
    *,
    min_interval_seconds: float = 300.0,
) -> bool:
    return record_quota_history(
        mitm_dir,
        state,
        min_interval_seconds=min_interval_seconds,
        history_filename=CODEX_QUOTA_HISTORY_FILENAME,
    )


def load_codex_quota_history(mitm_dir: Path, *, limit: int = 240) -> list[dict[str, Any]]:
    return load_quota_history(
        mitm_dir,
        limit=limit,
        history_filename=CODEX_QUOTA_HISTORY_FILENAME,
    )

def sync_codex_quota_from_byom(
    mitm_dir: Path,
    byom_quota: dict[str, Any] | None,
    *,
    force_overwrite: bool = False,
) -> dict[str, Any] | None:
    """Compare and persist a BYOM reading under the shared Codex writer lock."""
    with file_flock(_codex_quota_lock_path(mitm_dir)):
        return _sync_codex_quota_from_byom_locked(mitm_dir, byom_quota, force_overwrite=force_overwrite)


def _sync_codex_quota_from_byom_locked(
    mitm_dir: Path,
    byom_quota: dict[str, Any] | None,
    *,
    force_overwrite: bool,
) -> dict[str, Any] | None:
    if not isinstance(byom_quota, dict):
        return None
    primary = byom_quota.get("primary")
    secondary = byom_quota.get("secondary")
    if not isinstance(primary, dict) and not isinstance(secondary, dict):
        return None

    fetched_ts = _coerce_float(byom_quota.get("fetched_at"))
    if fetched_ts is not None and fetched_ts > 0:
        now_dt = datetime.fromtimestamp(fetched_ts, tz=timezone.utc)
    else:
        now_dt = datetime.now(timezone.utc)

    existing = load_codex_quota_state(mitm_dir)
    existing_tier_id = str((existing.get("tier") or {}).get("id") or "").strip().lower() if isinstance(existing, dict) else ""
    incoming_tier_id = str(byom_quota.get("plan_type") or "").strip().lower()
    same_tier = not (existing_tier_id and incoming_tier_id and existing_tier_id != incoming_tier_id)
    if isinstance(existing, dict) and same_tier:
        existing_dt = _parse_rfc3339(existing.get("updated_at"))
        has_existing_data = bool(
            (existing.get("five_hour") or {}).get("available")
            or (existing.get("one_week") or {}).get("available")
        )
        if has_existing_data and existing_dt is not None:
            # Strict monotonic freshness: NEVER regress to a strictly older observation,
            # even when force_overwrite=True (prevents out-of-order HTTP/header rollback).
            if now_dt < existing_dt:
                return None
            if not force_overwrite and now_dt == existing_dt:
                return None

    rate_limit: dict[str, Any] = {}
    for src_key, dst_key in (("primary", "primary_window"), ("secondary", "secondary_window")):
        raw_win = byom_quota.get(src_key)
        if isinstance(raw_win, dict):
            win = dict(raw_win)
            if win.get("used_percent") is None and win.get("remaining_percent") is not None:
                rem = _coerce_float(win.get("remaining_percent"))
                if rem is not None:
                    win["used_percent"] = round(max(0.0, min(100.0, 100.0 - rem)), 1)
            if win.get("reset_at") is None and win.get("reset_time_iso"):
                win["reset_at"] = win["reset_time_iso"]
            rate_limit[dst_key] = win

    body: dict[str, Any] = {"rate_limit": rate_limit}
    if byom_quota.get("plan_type"):
        body["plan_type"] = byom_quota["plan_type"]
    if isinstance(byom_quota.get("credits"), dict):
        body["credits"] = byom_quota["credits"]

    source = str(byom_quota.get("source") or "byom_wham_usage").strip()
    extracted = extract_codex_quota(source, body, now_ts=now_dt)
    if not extracted:
        return None

    existing_tier_id = str((existing.get("tier") or {}).get("id") or "").strip().lower()
    new_tier_id = str((extracted.get("tier") or {}).get("id") or "").strip().lower()
    base_state = (
        default_quota_state()
        if (existing_tier_id and new_tier_id and existing_tier_id != new_tier_id)
        else existing
    )
    merged = merge_quota_state(base_state, extracted)
    return save_codex_quota_state(mitm_dir, merged)


def refresh_codex_quota(
    mitm_dir: Path,
    *,
    timeout: float = 6.0,
    opener: Any = None,
) -> dict[str, Any]:
    """Actively query Codex WHAM usage/account endpoints via connected BYOM OAuth or cached MITM auth."""
    byom_error = ""
    if opener is None:
        try:
            from .byom.chatgpt_auth import ChatGPTAuthManager

            cgpt = ChatGPTAuthManager(Path(mitm_dir))
            if cgpt.load_account() is not None:
                byom_quota = cgpt.fetch_quota(force=True, timeout=timeout)
                state = sync_codex_quota_from_byom(Path(mitm_dir), byom_quota, force_overwrite=True)
                if state is not None:
                    return {
                        "ok": True,
                        "quota": state,
                        "refreshed_endpoints": ["/backend-api/wham/usage"],
                        "source": "byom_oauth",
                    }
        except Exception as exc:
            byom_error = str(exc)

    auth = load_codex_quota_auth(mitm_dir)
    host = str(auth.get("host") or "").strip() or "chatgpt.com"
    authorization = str(auth.get("authorization") or "").strip()
    cookie = str(auth.get("cookie") or "").strip()
    if not authorization and not cookie:
        if byom_error:
            return {
                "ok": False,
                "reason": "upstream_failed",
                "error": f"BYOM ChatGPT quota refresh failed: {byom_error}",
            }
        return {
            "ok": False,
            "reason": "no_auth",
            "error": "No captured Codex auth context yet; send a Codex request in IDE first.",
        }
    state = load_codex_quota_state(mitm_dir)
    endpoints_map = auth.get("endpoints") if isinstance(auth.get("endpoints"), dict) else {}
    candidate_paths: list[str] = []
    for key, default_path in (
        ("wham_usage", "/backend-api/wham/usage"),
        ("wham_accounts", "/backend-api/wham/accounts/check"),
    ):
        p = str(endpoints_map.get(key) or default_path).strip()
        if not p.startswith("/"):
            p = "/" + p
        if p not in candidate_paths:
            candidate_paths.append(p)

    headers: dict[str, str] = {"Accept": "application/json"}
    if authorization:
        headers["Authorization"] = authorization
    if cookie:
        headers["Cookie"] = cookie
    if auth.get("chatgpt_account_id"):
        headers["chatgpt-account-id"] = str(auth["chatgpt_account_id"])
    if auth.get("user_agent"):
        headers["User-Agent"] = str(auth["user_agent"])

    http_opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    refreshed: list[str] = []
    last_error = ""
    any_updated = False

    for ep_path in candidate_paths:
        url = f"https://{host}{ep_path}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with http_opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                raw = resp.read().decode("utf-8", errors="replace")
                resp_headers = dict(getattr(resp, "headers", {}) or {})
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code} from {ep_path}"
            continue
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            continue

        if status < 200 or status >= 300:
            last_error = f"HTTP {status} from {ep_path}"
            continue

        try:
            data = json.loads(raw)
        except ValueError:
            last_error = f"Invalid JSON from {ep_path}"
            continue

        if not isinstance(data, dict):
            continue

        extracted = extract_codex_quota(ep_path, data, headers=resp_headers)
        if extracted:
            state = merge_quota_state(state, extracted)
            any_updated = True
            refreshed.append(ep_path)

    if any_updated:
        save_codex_quota_state(mitm_dir, state)
        return {
            "ok": True,
            "quota": state,
            "refreshed_endpoints": refreshed,
        }

    return {
        "ok": False,
        "reason": "upstream_failed",
        "error": last_error or "Codex quota endpoints returned no quota data.",
    }


def _format_duration_compact(seconds: int | float | None) -> str:
    if seconds is None:
        return "n/a"
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    if minutes > 0:
        return f"{minutes}m"
    return f"{secs}s"


def _build_window_report(
    window: dict[str, Any],
    *,
    now: datetime,
    updated_dt: datetime | None,
    age_seconds: float | None,
    stale_after_seconds: float,
) -> dict[str, Any]:
    available = bool(window.get("available"))
    rem_pct = window.get("remaining_pct")
    used_pct = window.get("used_pct")
    if rem_pct is not None and (not isinstance(rem_pct, (int, float)) or not math.isfinite(float(rem_pct)) or not (0.0 <= float(rem_pct) <= 100.0)):
        rem_pct = None
    if used_pct is not None and (not isinstance(used_pct, (int, float)) or not math.isfinite(float(used_pct)) or not (0.0 <= float(used_pct) <= 100.0)):
        used_pct = None
    if available and rem_pct is None and used_pct is None:
        available = False
    elif available and rem_pct is not None and used_pct is None:
        used_pct = max(0.0, min(100.0, round(100.0 - float(rem_pct), 1)))
    elif available and used_pct is not None and rem_pct is None:
        rem_pct = max(0.0, min(100.0, round(100.0 - float(used_pct), 1)))

    reset_at = str(window.get("reset_at") or "")
    reset_dt = _parse_rfc3339(reset_at)
    expired = bool(available and reset_dt is not None and reset_dt <= now)
    reset_in_sec: int | None = None
    if reset_dt is not None:
        reset_in_sec = max(0, int((reset_dt - now).total_seconds()))

    stale = bool(
        available
        and (
            expired
            or updated_dt is None
            or (age_seconds is not None and age_seconds >= stale_after_seconds)
        )
    )
    return {
        "available": available,
        "stale": stale,
        "expired": expired,
        "remaining_pct": round(float(rem_pct), 1) if (available and rem_pct is not None) else None,
        "used_pct": round(float(used_pct), 1) if (available and used_pct is not None) else None,
        "reset_at": reset_at,
        "reset_in_sec": reset_in_sec,
        "label": str(window.get("label") or ""),
        "source": str(window.get("source") or ""),
    }


def build_quota_report(
    mitm_dir: Path | str,
    *,
    state_filename: str = QUOTA_STATE_FILENAME,
    stale_after_seconds: float = 21600.0,
    now_ts: datetime | None = None,
) -> dict[str, Any]:
    """Build a safe, non-misleading Gemini IDE quota report from MITM capture."""
    now = now_ts or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    mdir = Path(mitm_dir)
    state_path = mdir / state_filename
    file_exists = False
    try:
        file_exists = state_path.is_file()
    except OSError:
        file_exists = False

    raw = _safe_read_json_dict(state_path) if file_exists else None
    if not file_exists:
        capture_status = "missing"
        state = default_quota_state()
    elif raw is None:
        capture_status = "corrupt"
        state = default_quota_state()
    else:
        state = _sanitize_quota_state(raw)
        updated_dt_chk = _parse_rfc3339(state.get("updated_at"))
        has_any_window = bool(state["five_hour"].get("available") or state["one_week"].get("available"))
        has_tier = bool((state["tier"].get("name") or state["tier"].get("id") or "").strip())
        has_captured = bool(updated_dt_chk is not None or has_any_window or has_tier or state.get("sources_seen"))
        capture_status = "fresh" if has_captured else "never_captured"

    updated_at = str(state.get("updated_at") or "")
    updated_dt = _parse_rfc3339(updated_at)
    age_seconds: float | None = None
    if updated_dt is not None:
        age_seconds = max(0.0, (now - updated_dt).total_seconds())

    stale_thresh = max(1.0, float(stale_after_seconds))
    five_hour_rep = _build_window_report(
        state["five_hour"],
        now=now,
        updated_dt=updated_dt,
        age_seconds=age_seconds,
        stale_after_seconds=stale_thresh,
    )
    one_week_rep = _build_window_report(
        state["one_week"],
        now=now,
        updated_dt=updated_dt,
        age_seconds=age_seconds,
        stale_after_seconds=stale_thresh,
    )

    if capture_status == "fresh":
        if (
            updated_dt is None
            or (age_seconds is not None and age_seconds >= stale_thresh)
            or five_hour_rep["stale"]
            or one_week_rep["stale"]
        ):
            capture_status = "stale"

    tier_raw = state.get("tier") or {}
    tier_info = {
        "id": str(tier_raw.get("id") or ""),
        "name": str(tier_raw.get("name") or ""),
        "project": str(tier_raw.get("project") or ""),
        "credits_remaining": tier_raw.get("credits_remaining"),
        "credits": list(tier_raw.get("credits") or []),
    }

    warnings: list[str] = []
    if capture_status == "missing":
        warnings.append("Quota state file not found; no CloudCode quota has been captured yet.")
    elif capture_status == "corrupt":
        warnings.append("Quota state file is corrupt or unreadable; refusing to display misleading numbers.")
    elif capture_status == "never_captured":
        warnings.append("Quota state has no captured windows yet; send a request via MITM proxy first.")
    elif capture_status == "stale":
        warnings.append("Quota snapshot is stale or a reset window has already elapsed; numbers may be outdated.")

    return {
        "mitm_dir": str(mdir),
        "state_file": str(state_path),
        "capture_status": capture_status,
        "stale": capture_status == "stale",
        "updated_at": updated_at,
        "age_seconds": int(age_seconds) if age_seconds is not None else None,
        "tier": tier_info,
        "five_hour": five_hour_rep,
        "one_week": one_week_rep,
        "warnings": warnings,
    }


def _format_window_line(name: str, win: dict[str, Any] | None, capture_status: str) -> str:
    if capture_status in ("missing", "corrupt", "never_captured"):
        return f"  {name}: n/a ({capture_status})"
    if not isinstance(win, dict) or not win.get("available"):
        return f"  {name}: n/a (not captured)"
    rem = win.get("remaining_pct")
    used = win.get("used_pct")
    if rem is None or used is None:
        return f"  {name}: n/a (invalid)"
    tags: list[str] = []
    if win.get("expired"):
        tags.append("EXPIRED")
    elif win.get("stale"):
        tags.append("STALE")
    tag_str = f" [{'/'.join(tags)}]" if tags else ""
    reset_at = str(win.get("reset_at") or "").strip()
    reset_in = win.get("reset_in_sec")
    if reset_at:
        if win.get("expired"):
            reset_str = f" · reset elapsed ({reset_at})"
        elif reset_in is not None:
            reset_str = f" · resets in {_format_duration_compact(reset_in)} ({reset_at})"
        else:
            reset_str = f" · resets {reset_at}"
    else:
        reset_str = ""
    return f"  {name}: {rem:.1f}% left ({used:.1f}% used){reset_str}{tag_str}"


def format_quota_report(report: dict[str, Any]) -> str:
    """Format a quota report dict into concise, human-readable text."""
    status = str(report.get("capture_status") or "unknown").upper()
    age_sec = report.get("age_seconds")
    age_note = f" (age {_format_duration_compact(age_sec)})" if age_sec is not None else ""
    lines = [f"Gemini Quota Report [{status}{age_note}]"]

    tier = report.get("tier") if isinstance(report.get("tier"), dict) else {}
    tier_parts: list[str] = []
    t_name = str(tier.get("name") or "").strip()
    t_id = str(tier.get("id") or "").strip()
    t_proj = str(tier.get("project") or "").strip()
    if t_name and t_id and t_id.lower() not in t_name.lower():
        tier_parts.append(f"{t_name} ({t_id})")
    elif t_name or t_id:
        tier_parts.append(t_name or t_id)
    if t_proj:
        tier_parts.append(f"project={t_proj}")
    credits_rem = tier.get("credits_remaining")
    if credits_rem is not None:
        tier_parts.append(f"credits={credits_rem}")
    else:
        credits_list = tier.get("credits") or []
        c_items = [
            f"{c.get('type') or 'credits'}:{c.get('amount') if c.get('amount') is not None else ('min ' + str(c.get('minimum')))}"
            for c in credits_list
            if isinstance(c, dict) and (c.get("amount") is not None or c.get("minimum") is not None)
        ]
        if c_items:
            tier_parts.append("credits=" + ", ".join(c_items))
    if tier_parts:
        lines.append("Tier: " + " · ".join(tier_parts))

    for w in report.get("warnings") or []:
        lines.append(f"Warning: {w}")

    cap_status = str(report.get("capture_status") or "unknown")
    lines.append(_format_window_line("5h", report.get("five_hour"), cap_status))
    lines.append(_format_window_line("1w", report.get("one_week"), cap_status))

    return "\n".join(lines)


