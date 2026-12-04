"""QuotaTracker: extract and merge rolling 5h/1w Antigravity quota state."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .state_store import atomic_write_json, read_json_dict

QUOTA_STATE_FILENAME = "quota_state.json"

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


def load_quota_state(mitm_dir: Path) -> dict[str, Any]:
    state = default_quota_state()
    raw = read_json_dict(mitm_dir / QUOTA_STATE_FILENAME)
    if raw is None:
        return state
    for key in (
        "updated_at",
        "sources_seen",
        "tier",
        "five_hour",
        "one_week",
        "groups",
        "groups_updated_at",
        "models",
        "models_updated_at",
    ):
        if key in raw and type(raw[key]) is type(state[key]):
            if isinstance(state[key], dict):
                merged = dict(state[key])
                merged.update(raw[key])
                state[key] = merged
            else:
                state[key] = raw[key]
    return state


def save_quota_state(mitm_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    atomic_write_json(mitm_dir / QUOTA_STATE_FILENAME, state, indent=2)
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
    text = " ".join(part for part in (label, bucket_id, description) if part)
    if _QUOTA_5H_RE.search(text):
        return "5h"
    if _QUOTA_1W_RE.search(text):
        return "1w"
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
    state = default_quota_state()
    if isinstance(existing, dict):
        for key in state:
            if key in existing and type(existing[key]) is type(state[key]):
                if isinstance(state[key], dict):
                    merged = dict(state[key])
                    merged.update(existing[key])
                    state[key] = merged
                else:
                    state[key] = existing[key]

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

    groups_dt = _parse_rfc3339(str(state.get("groups_updated_at") or ""))
    models_dt = _parse_rfc3339(str(state.get("models_updated_at") or ""))
    models_is_newer = models_dt is not None and (groups_dt is None or models_dt > groups_dt)

    g_5h = [b for b in group_buckets if b.get("window") == "5h"]
    m_5h = [b for b in model_buckets if b.get("window") == "5h"]
    b_5h = m_5h if (models_is_newer and m_5h) else (g_5h or m_5h)

    g_1w = [b for b in group_buckets if b.get("window") == "1w"]
    m_1w = [b for b in model_buckets if b.get("window") == "1w"]
    b_1w = m_1w if (models_is_newer and m_1w) else (g_1w or m_1w)

    state["five_hour"] = _summarize_window_meter(b_5h, default_label="5-Hour Tier")
    state["one_week"] = _summarize_window_meter(b_1w, default_label="1-Week Tier")
    return state
