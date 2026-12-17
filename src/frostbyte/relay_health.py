"""Read-only Relay Health self-diagnostic for FrostByte.

Reports transport mode, sidecar health-cache state (without probing),
relay login state, last expansion outcome/reason, and recent debate gate
outcomes so operators can see at a glance why a debate or expansion stalled.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from . import collab_blackboard, relay_doctor, web_relay_client
from .config import resolve_data_dir
from .web_relay_store import DEFAULT_ACCOUNT_ID, validate_account_id


def _read_json_readonly(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _resolve_relay_dir_ro(
    relay_dir: Path | str | None = None,
    *,
    data_dir: Path | str | None = None,
) -> Path:
    if relay_dir is not None:
        return Path(relay_dir).expanduser().resolve()
    env_dir = (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if data_dir is not None:
        return (Path(data_dir).expanduser() / "web_relay").resolve()
    return (resolve_data_dir() / "web_relay").resolve()


def _resolve_collab_dir_ro(
    collab_dir: Path | str | None = None,
    *,
    data_dir: Path | str | None = None,
) -> Path:
    if collab_dir is not None:
        return Path(collab_dir).expanduser().resolve()
    env_dir = (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if data_dir is not None:
        return (Path(data_dir).expanduser() / "collab").resolve()
    return collab_blackboard.resolve_collab_dir(None)


def _load_relay_state_ro(
    relay_dir: Path,
    *,
    account_id: str | None = None,
) -> tuple[str, dict[str, Any]]:
    meta = _read_json_readonly(relay_dir / "accounts.json")
    aid = (
        validate_account_id(account_id)
        if account_id
        else validate_account_id(str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID))
    )
    acct_state = _read_json_readonly(relay_dir / "accounts" / aid / "state.json")
    global_cfg = meta.get("global") if isinstance(meta.get("global"), dict) else {}
    return aid, {**acct_state, **global_cfg}


def _scan_recent_boards_ro(collab_dir: Path, *, limit: int = 30) -> list[dict[str, Any]]:
    if not collab_dir.is_dir():
        return []
    entries: list[tuple[float, Path]] = []
    try:
        with os.scandir(collab_dir) as it:
            for de in it:
                name = de.name
                if not name.endswith(".json") or name.startswith("."):
                    continue
                if not de.is_file():
                    continue
                try:
                    mtime = de.stat().st_mtime
                except OSError:
                    continue
                entries.append((mtime, Path(de.path)))
    except OSError:
        return []
    entries.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, Any]] = []
    for _mtime, path in entries[: max(1, int(limit))]:
        data = _read_json_readonly(path)
        if data:
            out.append(data)
    return out


def _extract_last_expansion(boards: list[dict[str, Any]]) -> dict[str, Any]:
    for b in boards:
        exp_state = str(b.get("expansion_state") or "idle").strip() or "idle"
        exp_err = str(b.get("expansion_last_error") or "").strip()
        exp_report = str(b.get("expansion_report") or "").strip()
        exp_hist = b.get("expansion_history") if isinstance(b.get("expansion_history"), list) else []
        if exp_state == "idle" and not exp_err and not exp_report and not exp_hist:
            continue
        if exp_err:
            outcome = "error"
        elif exp_state == "done":
            if int(b.get("expansion_no_value_streak") or 0) > 0 and not exp_hist:
                outcome = "no_value"
            else:
                outcome = "done"
        else:
            outcome = exp_state
        reason = exp_err or exp_report
        if exp_err and exp_report and exp_err not in exp_report:
            reason = f"{exp_err} ({exp_report})"
        return {
            "outcome": outcome,
            "state": exp_state,
            "reason": reason[:240],
            "session_key": str(b.get("session_key") or ""),
            "round": int(b.get("expansion_round") or 0),
            "updated_at": str(b.get("updated_at_iso") or ""),
        }
    return {
        "outcome": "none",
        "state": "idle",
        "reason": "",
        "session_key": "",
        "round": 0,
        "updated_at": "",
    }


def _extract_debate_gates(boards: list[dict[str, Any]], *, last_n: int) -> list[dict[str, Any]]:
    cap = max(1, min(20, int(last_n)))
    gates: list[dict[str, Any]] = []
    for b in boards:
        has_debate = bool(
            (b.get("plan_debate_log") or [])
            or str(b.get("plan_hash") or "").strip()
            or str(b.get("debate_status") or "idle") != "idle"
            or str(b.get("plan_consensus") or "none") != "none"
        )
        if not has_debate:
            continue
        gate = collab_blackboard.compute_debate_convergence(dict(b))
        gates.append({
            "session_key": str(b.get("session_key") or ""),
            "gate": gate,
            "debate_status": str(b.get("debate_status") or "idle"),
            "plan_consensus": str(b.get("plan_consensus") or "none"),
            "plan_hash": str(b.get("plan_hash") or ""),
            "debate_last_error": str(b.get("debate_last_error") or ""),
            "updated_at": str(b.get("updated_at_iso") or ""),
        })
        if len(gates) >= cap:
            break
    return gates


def get_relay_health_status(
    *,
    relay_dir: Path | str | None = None,
    collab_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    account_id: str | None = None,
    last_n: int = 5,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Return a strictly side-effect-free Relay Health snapshot.

    Never probes the sidecar/CDP/relay over the network, never mutates
    `_SIDECAR_HEALTH_CACHE`, and never creates directories or lock files.
    """
    now = float(time.time() if now_ts is None else now_ts)
    rdir = _resolve_relay_dir_ro(relay_dir, data_dir=data_dir)
    cdir = _resolve_collab_dir_ro(collab_dir, data_dir=data_dir)

    eff_acct, state = _load_relay_state_ro(rdir, account_id=account_id)
    transport_mode = web_relay_client._relay_transport_mode()
    cdp_http_viable = state.get("logged_in") is not False

    sidecar_url = str(
        state.get("sidecar_url")
        or os.environ.get("FROSTBYTE_SIDECAR_URL")
        or "http://127.0.0.1:8081"
    ).strip().rstrip("/")

    ent = web_relay_client._SIDECAR_HEALTH_CACHE.get(sidecar_url) if sidecar_url else None
    if ent is not None:
        cached_ts = float(ent[0])
        cached_ok = bool(ent[1])
        age_sec: float | None = max(0.0, round(now - cached_ts, 2))
        sidecar_info: dict[str, Any] = {
            "url": sidecar_url,
            "reachable": cached_ok,
            "cache_age_sec": age_sec,
            "cache_fresh": (now - cached_ts) < 15.0,
            "cached": True,
        }
    else:
        sidecar_info = {
            "url": sidecar_url,
            "reachable": None,
            "cache_age_sec": None,
            "cache_fresh": False,
            "cached": False,
        }

    logged_in = bool(state.get("logged_in"))
    relay_info = {
        "account_id": eff_acct,
        "logged_in": logged_in,
        "logged_in_known": "logged_in" in state,
        "last_error": str(state.get("last_error") or ""),
    }

    boards = _scan_recent_boards_ro(cdir, limit=max(30, int(last_n) * 3))
    last_expansion = _extract_last_expansion(boards)
    debate_gates = _extract_debate_gates(boards, last_n=last_n)

    if transport_mode == "sidecar" and sidecar_info["reachable"] is False and not cdp_http_viable:
        severity = "critical"
    elif transport_mode != "sidecar" and not logged_in:
        severity = "critical"
    elif (
        (transport_mode == "sidecar" and sidecar_info["reachable"] is False)
        or not logged_in
        or last_expansion["outcome"] == "error"
    ):
        severity = "warning"
    else:
        severity = "ok"

    return {
        "ok": True,
        "overall_severity": severity,
        "exit_code": int(relay_doctor.EXIT_CODE_BY_SEVERITY.get(severity, 1)),
        "transport_mode": transport_mode,
        "cdp_http_viable": bool(cdp_http_viable),
        "sidecar": sidecar_info,
        "relay": relay_info,
        "last_expansion": last_expansion,
        "debate_gates": debate_gates,
        "relay_dir": str(rdir),
        "collab_dir": str(cdir),
    }


def build_relay_health_report(
    *,
    base_dir: Path | str | None = None,
    collab_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    last_n: int = 5,
    timeout_sec: float = 1.5,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Structured CLI/report wrapper around `get_relay_health_status`."""
    _ = timeout_sec  # kept for CLI contract parity; diagnostic never performs network probes
    return get_relay_health_status(
        relay_dir=base_dir,
        collab_dir=collab_dir,
        data_dir=data_dir,
        last_n=last_n,
        now_ts=now_ts,
    )


def format_relay_health_report(report: dict[str, Any]) -> str:
    sev = str(report.get("overall_severity") or "unknown").upper()
    sc = report.get("sidecar") or {}
    rl = report.get("relay") or {}
    exp = report.get("last_expansion") or {}
    gates = report.get("debate_gates") or []

    sc_reach = sc.get("reachable")
    sc_lbl = "reachable" if sc_reach is True else ("unreachable" if sc_reach is False else "uncached")
    sc_age = f"{sc.get('cache_age_sec')}s" if sc.get("cache_age_sec") is not None else "n/a"

    lines = [
        f"FrostByte Relay Health [{sev}]",
        f"Transport: {report.get('transport_mode', 'unknown')} (cdp_http_viable={report.get('cdp_http_viable')})",
        f"Sidecar: {sc_lbl} (cache_age={sc_age}, fresh={sc.get('cache_fresh')}, url={sc.get('url', '')})",
        f"Relay: logged_in={rl.get('logged_in')} (account={rl.get('account_id', 'default')})",
        f"Last Expansion: {exp.get('outcome', 'none')} — {exp.get('reason') or 'no details'}",
    ]
    if gates:
        gate_str = ", ".join(f"{g.get('session_key', '')}:{g.get('gate', '')}" for g in gates)
        lines.append(f"Recent Debate Gates ({len(gates)}): {gate_str}")
    else:
        lines.append("Recent Debate Gates: none")
    return "\n".join(lines)
