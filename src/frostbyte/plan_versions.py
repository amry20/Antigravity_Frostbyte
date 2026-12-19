"""Plan Versioning and Safe Git Rollback for FrostByte's collaboration pipeline.

Persists one compact version record per approved/delivered plan under
`<collab_dir>/versions/<session_key>.json` (fingerprints + diff summary only;
never full file contents or secrets) and provides guarded git rollback.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import collab_blackboard
from .collab_blackboard import file_flock

PLAN_VERSION_SCHEMA = "fb.plan.version.v1"
MAX_VERSIONS_PER_SESSION = 50
MAX_FILES_PER_VERSION = 100
MAX_CONTRACT_ITEMS = 24
MAX_DIFF_SUMMARY_CHARS = 800
MAX_GOAL_SUMMARY_CHARS = 240


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scrub(text: str) -> str:
    raw = str(text or "")
    if not raw:
        return ""
    try:
        from .smart_router import scrub_secrets

        cleaned, _ = scrub_secrets(raw)
        return cleaned
    except Exception:
        return raw


def compute_goal_fingerprint(goal_text: str | None) -> str:
    norm = re.sub(r"\s+", " ", str(goal_text or "").strip().lower())
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]


def versions_dir(base_dir: Path | str | None = None) -> Path:
    return collab_blackboard.resolve_collab_dir(base_dir) / "versions"


def _version_paths(session_key: str, base_dir: Path | str | None = None) -> tuple[Path, Path]:
    sid = collab_blackboard.validate_session_key(session_key)
    vdir = versions_dir(base_dir)
    return vdir / f"{sid}.json", vdir / f".{sid}.lock"


def _read_store_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema": PLAN_VERSION_SCHEMA, "versions": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        if isinstance(data, dict) and isinstance(data.get("versions"), list):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"schema": PLAN_VERSION_SCHEMA, "versions": []}


def _write_store_unlocked(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(payload)
    os.replace(tmp, path)


def _run_git(cwd: Path, args: list[str], *, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _resolve_cwd(board: dict[str, Any] | None = None, cwd: Path | str | None = None) -> Path | None:
    cand = cwd or (board.get("workspace_cwd") if isinstance(board, dict) else None)
    if cand:
        p = Path(cand).expanduser()
        if p.is_dir():
            return p.resolve()
    return None


def _git_repo_root(cwd: Path | None) -> Path | None:
    if cwd is None or not cwd.is_dir():
        return None
    try:
        res = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    out = res.stdout.strip()
    return Path(out).resolve() if out else None


def _git_head(cwd: Path | None) -> str:
    if cwd is None:
        return ""
    try:
        res = _run_git(cwd, ["rev-parse", "HEAD"])
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def _git_status_porcelain(cwd: Path) -> list[str]:
    try:
        res = _run_git(cwd, ["status", "--porcelain"])
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    return [line for line in res.stdout.splitlines() if line.strip()]


def _git_changed_files(cwd: Path, base_ref: str = "") -> list[str]:
    files: list[str] = []
    seen: set[str] = set()

    def _add(fp: str) -> None:
        norm = str(fp or "").strip().replace("\\", "/")
        if norm and norm not in seen:
            seen.add(norm)
            files.append(norm)

    if base_ref:
        try:
            res = _run_git(cwd, ["diff", "--name-only", base_ref, "HEAD"])
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    _add(line)
        except (OSError, subprocess.SubprocessError):
            pass

    for line in _git_status_porcelain(cwd):
        # Porcelain v1: "XY path" or "XY old -> new"
        path_part = line[3:] if len(line) > 3 else ""
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1]
        _add(path_part.strip().strip('"'))

    return files[:MAX_FILES_PER_VERSION]


def _git_diff_stat_and_fingerprint(cwd: Path | None, base_ref: str = "", files: list[str] | None = None) -> tuple[str, str]:
    if cwd is None:
        names = files or []
        summary = f"{len(names)} file(s)" if names else "no git repo"
        fp = hashlib.sha256("|".join(sorted(names)).encode("utf-8", errors="replace")).hexdigest()[:16] if names else ""
        return summary, fp

    stat_parts: list[str] = []
    fp_hasher = hashlib.sha256()

    if base_ref:
        try:
            r_stat = _run_git(cwd, ["diff", "--stat", base_ref, "HEAD"])
            if r_stat.returncode == 0 and r_stat.stdout.strip():
                stat_parts.append(r_stat.stdout.strip())
            r_raw = _run_git(cwd, ["diff", "--raw", base_ref, "HEAD"])
            if r_raw.returncode == 0:
                fp_hasher.update(r_raw.stdout.encode("utf-8", errors="replace"))
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        r_wt_stat = _run_git(cwd, ["diff", "--stat", "HEAD"])
        if r_wt_stat.returncode == 0 and r_wt_stat.stdout.strip():
            stat_parts.append(r_wt_stat.stdout.strip())
        r_wt_raw = _run_git(cwd, ["diff", "--raw", "HEAD"])
        if r_wt_raw.returncode == 0:
            fp_hasher.update(r_wt_raw.stdout.encode("utf-8", errors="replace"))
    except (OSError, subprocess.SubprocessError):
        pass

    for line in _git_status_porcelain(cwd):
        fp_hasher.update((line + "\n").encode("utf-8", errors="replace"))

    summary_raw = "\n".join(stat_parts).strip()
    if not summary_raw and files:
        summary_raw = f"{len(files)} file(s): " + ", ".join(files[:8])
    summary = _scrub(summary_raw)[:MAX_DIFF_SUMMARY_CHARS]
    return summary, fp_hasher.hexdigest()[:16]


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return "missing"
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return "unreadable"


def _compute_file_fingerprints(cwd: Path | None, files: list[str]) -> dict[str, str]:
    if cwd is None or not files:
        return {}
    fps: dict[str, str] = {}
    for rel in files[:MAX_FILES_PER_VERSION]:
        norm = str(rel or "").strip().replace("\\", "/")
        if not norm:
            continue
        target = (cwd / norm).resolve()
        try:
            target.relative_to(cwd.resolve())
        except ValueError:
            continue
        fps[norm] = _file_sha256(target)
    return fps


def _sanitize_contract(raw_contract: Any) -> list[dict[str, str]]:
    if not isinstance(raw_contract, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw_contract[:MAX_CONTRACT_ITEMS]:
        if not isinstance(item, dict):
            continue
        name = _scrub(str(item.get("name") or "").strip())[:120]
        if not name:
            continue
        out.append(
            {
                "type": str(item.get("type") or "").strip()[:32],
                "name": name,
                "value": _scrub(str(item.get("value") or "").strip())[:160],
            }
        )
    return out


def _normalize_files(raw_files: list[str] | None, cwd: Path | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    root_resolved = cwd.resolve() if cwd is not None else None
    for f in raw_files or []:
        s = str(f or "").strip()
        if not s:
            continue
        p = Path(s)
        if p.is_absolute() and root_resolved is not None:
            try:
                s = str(p.resolve().relative_to(root_resolved))
            except ValueError:
                s = str(p)
        norm = s.replace("\\", "/")
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out[:MAX_FILES_PER_VERSION]


def record_approved_plan_version(
    board: dict[str, Any],
    *,
    cwd: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Record or update a version entry when a debate plan reaches 3-party approval."""
    if not isinstance(board, dict):
        return None
    plan_hash = str(board.get("approved_plan_hash") or board.get("plan_hash") or "").strip()
    if not plan_hash:
        return None
    sid = collab_blackboard.validate_session_key(str(board.get("session_key") or "default"))
    eff_cwd = _resolve_cwd(board, cwd)
    repo_root = _git_repo_root(eff_cwd) or eff_cwd
    goal_raw = str(board.get("primary_goal") or board.get("goal_summary") or "").strip()
    goal_fp = compute_goal_fingerprint(goal_raw)
    goal_summary = _scrub(goal_raw)[:MAX_GOAL_SUMMARY_CHARS]
    contract = _sanitize_contract(board.get("debate_agreed_contract"))
    head_ref = _git_head(repo_root)
    now = time.time()
    now_iso = _utc_now_iso()

    vpath, lpath = _version_paths(sid, base_dir)
    with file_flock(lpath):
        store = _read_store_unlocked(vpath)
        versions = [dict(v) for v in (store.get("versions") or []) if isinstance(v, dict)]
        existing_idx = next((i for i, v in enumerate(versions) if str(v.get("plan_hash") or "") == plan_hash), None)
        if existing_idx is not None:
            rec = dict(versions[existing_idx])
            rec["contract"] = contract or rec.get("contract") or []
            if goal_fp and not rec.get("goal_fingerprint"):
                rec["goal_fingerprint"] = goal_fp
                rec["goal_summary"] = goal_summary
            if head_ref and not rec.get("baseline_head"):
                rec["baseline_head"] = head_ref
            if repo_root is not None and not rec.get("workspace_cwd"):
                rec["workspace_cwd"] = str(repo_root)
            rec["approved_at"] = rec.get("approved_at") or now
            rec["approved_at_iso"] = rec.get("approved_at_iso") or now_iso
            versions[existing_idx] = rec
        else:
            rec = {
                "schema": PLAN_VERSION_SCHEMA,
                "version_id": f"{plan_hash}@{int(now)}",
                "plan_hash": plan_hash,
                "session_key": sid,
                "goal_fingerprint": goal_fp,
                "goal_summary": goal_summary,
                "contract": contract,
                "files": [],
                "file_fingerprints": {},
                "diff_fingerprint": "",
                "diff_summary": "",
                "baseline_head": head_ref,
                "delivered_head": "",
                "status": "approved",
                "approved_at": now,
                "approved_at_iso": now_iso,
                "delivered_at": None,
                "delivered_at_iso": "",
                "workspace_cwd": str(repo_root) if repo_root is not None else "",
            }
            versions.append(rec)
        if len(versions) > MAX_VERSIONS_PER_SESSION:
            versions = versions[-MAX_VERSIONS_PER_SESSION:]
        _write_store_unlocked(vpath, {"schema": PLAN_VERSION_SCHEMA, "session_key": sid, "versions": versions})
        return rec


def record_delivered_plan_version(
    board: dict[str, Any],
    *,
    plan_hash: str = "",
    diff_hash: str = "",
    files: list[str] | None = None,
    cwd: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Finalize a version record with delivered files, fingerprints, and diff summary."""
    if not isinstance(board, dict):
        return None
    sid = collab_blackboard.validate_session_key(str(board.get("session_key") or "default"))
    eff_plan_hash = str(
        plan_hash or board.get("approved_plan_hash") or board.get("plan_hash") or ""
    ).strip()
    eff_cwd = _resolve_cwd(board, cwd)
    repo_root = _git_repo_root(eff_cwd) or eff_cwd
    goal_raw = str(board.get("primary_goal") or board.get("goal_summary") or "").strip()
    goal_fp = compute_goal_fingerprint(goal_raw)
    goal_summary = _scrub(goal_raw)[:MAX_GOAL_SUMMARY_CHARS]
    contract = _sanitize_contract(board.get("debate_agreed_contract"))
    now = time.time()
    now_iso = _utc_now_iso()

    vpath, lpath = _version_paths(sid, base_dir)
    with file_flock(lpath):
        store = _read_store_unlocked(vpath)
        versions = [dict(v) for v in (store.get("versions") or []) if isinstance(v, dict)]

        target_idx: int | None = None
        if eff_plan_hash:
            target_idx = next(
                (i for i in range(len(versions) - 1, -1, -1) if str(versions[i].get("plan_hash") or "") == eff_plan_hash),
                None,
            )
        elif versions:
            target_idx = len(versions) - 1
            eff_plan_hash = str(versions[target_idx].get("plan_hash") or "")

        if not eff_plan_hash:
            return None

        base_head = ""
        if target_idx is not None:
            base_head = str(versions[target_idx].get("baseline_head") or "").strip()
        delivered_head = _git_head(repo_root)
        if not base_head:
            base_head = delivered_head

        raw_files: list[str] = []
        if files:
            raw_files.extend(files)
        raw_files.extend(str(f) for f in (board.get("modified_files") or []) if str(f).strip())
        if repo_root is not None and _git_repo_root(repo_root) is not None:
            raw_files.extend(_git_changed_files(repo_root, base_ref=base_head if base_head != delivered_head else ""))
        norm_files = _normalize_files(raw_files, repo_root)

        file_fps = _compute_file_fingerprints(repo_root, norm_files)
        diff_summary, computed_diff_fp = _git_diff_stat_and_fingerprint(
            repo_root if _git_repo_root(repo_root) is not None else None,
            base_ref=base_head if base_head != delivered_head else "",
            files=norm_files,
        )
        eff_diff_fp = str(diff_hash or board.get("approved_diff_hash") or computed_diff_fp or "").strip()[:64]

        if target_idx is not None:
            rec = dict(versions[target_idx])
            rec["files"] = norm_files or rec.get("files") or []
            rec["file_fingerprints"] = file_fps or rec.get("file_fingerprints") or {}
            rec["diff_fingerprint"] = eff_diff_fp or rec.get("diff_fingerprint") or ""
            rec["diff_summary"] = diff_summary or rec.get("diff_summary") or ""
            rec["delivered_head"] = delivered_head or rec.get("delivered_head") or ""
            if not rec.get("baseline_head"):
                rec["baseline_head"] = base_head
            if contract:
                rec["contract"] = contract
            if goal_fp and not rec.get("goal_fingerprint"):
                rec["goal_fingerprint"] = goal_fp
                rec["goal_summary"] = goal_summary
            if repo_root is not None:
                rec["workspace_cwd"] = str(repo_root)
            rec["status"] = "delivered"
            rec["delivered_at"] = now
            rec["delivered_at_iso"] = now_iso
            versions[target_idx] = rec
        else:
            rec = {
                "schema": PLAN_VERSION_SCHEMA,
                "version_id": f"{eff_plan_hash}@{int(now)}",
                "plan_hash": eff_plan_hash,
                "session_key": sid,
                "goal_fingerprint": goal_fp,
                "goal_summary": goal_summary,
                "contract": contract,
                "files": norm_files,
                "file_fingerprints": file_fps,
                "diff_fingerprint": eff_diff_fp,
                "diff_summary": diff_summary,
                "baseline_head": base_head,
                "delivered_head": delivered_head,
                "status": "delivered",
                "approved_at": now,
                "approved_at_iso": now_iso,
                "delivered_at": now,
                "delivered_at_iso": now_iso,
                "workspace_cwd": str(repo_root) if repo_root is not None else "",
            }
            versions.append(rec)

        if len(versions) > MAX_VERSIONS_PER_SESSION:
            versions = versions[-MAX_VERSIONS_PER_SESSION:]
        _write_store_unlocked(vpath, {"schema": PLAN_VERSION_SCHEMA, "session_key": sid, "versions": versions})
        return rec


def list_plan_versions(session_key: str, *, base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    sid = collab_blackboard.validate_session_key(session_key)
    vpath, _ = _version_paths(sid, base_dir)
    store = _read_store_unlocked(vpath)
    return [dict(v) for v in (store.get("versions") or []) if isinstance(v, dict)]


def _find_in_other_sessions(
    plan_hash: str, current_sid: str, *, base_dir: Path | str | None = None
) -> str | None:
    vdir = versions_dir(base_dir)
    if not vdir.is_dir():
        return None
    for p in vdir.glob("*.json"):
        if p.stem == current_sid:
            continue
        store = _read_store_unlocked(p)
        for v in store.get("versions") or []:
            if isinstance(v, dict) and str(v.get("plan_hash") or "") == plan_hash:
                return str(v.get("session_key") or p.stem)
    return None


def _resolve_target_version(versions: list[dict[str, Any]], target: str) -> tuple[dict[str, Any] | None, str]:
    tok = str(target or "").strip()
    if not tok:
        return None, "empty_target"
    if not versions:
        return None, "no_versions"
    if tok.lower() == "last":
        return versions[-1], ""
    exact = [v for v in versions if str(v.get("plan_hash") or "") == tok]
    if exact:
        return exact[-1], ""
    if len(tok) >= 6:
        pref = [v for v in versions if str(v.get("plan_hash") or "").startswith(tok)]
        if len(pref) == 1:
            return pref[0], ""
        if len(pref) > 1:
            return None, "ambiguous_plan_hash"
    return None, "not_found"


def rollback_plan_version(
    session_key: str,
    target: str,
    *,
    cwd: Path | str | None = None,
    expected_goal: str = "",
    force: bool = False,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Safely revert tracked working-tree files to a prior approved plan version using git."""
    sid = collab_blackboard.validate_session_key(session_key)
    versions = list_plan_versions(sid, base_dir=base_dir)
    ver, err_code = _resolve_target_version(versions, target)
    if ver is None:
        other_sid = _find_in_other_sessions(str(target or "").strip(), sid, base_dir=base_dir) if target != "last" else None
        if other_sid:
            return {
                "ok": False,
                "rollback_status": "refused_cross_session",
                "session_key": sid,
                "target": target,
                "owner_session_key": other_sid,
                "error": f"Refusing rollback: plan '{target}' belongs to session '{other_sid}', not '{sid}'.",
            }
        return {
            "ok": False,
            "rollback_status": err_code or "not_found",
            "session_key": sid,
            "target": target,
            "error": f"Plan version '{target}' not found for session '{sid}' ({err_code}).",
        }

    if str(ver.get("session_key") or sid) != sid:
        return {
            "ok": False,
            "rollback_status": "refused_cross_session",
            "session_key": sid,
            "target": target,
            "error": f"Refusing rollback across different session_key ('{ver.get('session_key')}' != '{sid}').",
        }

    # Cross-goal guard: compare expected_goal (or current blackboard goal) against recorded goal_fingerprint.
    eff_goal = str(expected_goal or "").strip()
    if not eff_goal:
        board = collab_blackboard.load_blackboard(sid, base_dir=base_dir)
        eff_goal = str(board.get("primary_goal") or board.get("goal_summary") or "").strip()
    ver_goal_fp = str(ver.get("goal_fingerprint") or "").strip()
    if eff_goal and ver_goal_fp:
        cur_goal_fp = compute_goal_fingerprint(eff_goal)
        if cur_goal_fp and cur_goal_fp != ver_goal_fp:
            return {
                "ok": False,
                "rollback_status": "refused_goal_mismatch",
                "session_key": sid,
                "plan_hash": ver.get("plan_hash"),
                "error": "Refusing rollback: current goal does not match the recorded version's goal.",
            }

    eff_cwd = Path(cwd).expanduser().resolve() if cwd else (
        Path(ver["workspace_cwd"]).expanduser().resolve() if ver.get("workspace_cwd") else Path.cwd().resolve()
    )
    repo_root = _git_repo_root(eff_cwd)
    if repo_root is None:
        return {
            "ok": False,
            "rollback_status": "not_a_git_repo",
            "session_key": sid,
            "plan_hash": ver.get("plan_hash"),
            "error": f"Refusing rollback: '{eff_cwd}' is not inside a git repository.",
        }

    dirty_lines = _git_status_porcelain(repo_root)
    if dirty_lines and not force:
        return {
            "ok": False,
            "rollback_status": "refused_dirty",
            "session_key": sid,
            "plan_hash": ver.get("plan_hash"),
            "dirty_files": dirty_lines[:30],
            "error": (
                f"Refusing rollback: working tree has {len(dirty_lines)} uncommitted change(s) "
                "that would be clobbered (commit/stash or pass --force)."
            ),
        }

    target_ref = str(ver.get("delivered_head") or ver.get("baseline_head") or "").strip()
    if not target_ref:
        return {
            "ok": False,
            "rollback_status": "missing_git_ref",
            "session_key": sid,
            "plan_hash": ver.get("plan_hash"),
            "error": "Refusing rollback: version record has no recorded git commit reference.",
        }

    chk = _run_git(repo_root, ["rev-parse", "--verify", f"{target_ref}^{{commit}}"])
    if chk.returncode != 0:
        return {
            "ok": False,
            "rollback_status": "invalid_git_ref",
            "session_key": sid,
            "plan_hash": ver.get("plan_hash"),
            "target_ref": target_ref,
            "error": f"Refusing rollback: git ref '{target_ref}' is not a valid commit.",
        }

    reverted_files: list[str] = []
    removed_files: list[str] = []

    # 1. Diff between target_ref and HEAD: identify files added vs modified/deleted since target_ref.
    diff_res = _run_git(repo_root, ["diff", "--name-status", "-z", target_ref, "HEAD"])
    if diff_res.returncode != 0:
        return {
            "ok": False,
            "rollback_status": "git_error",
            "session_key": sid,
            "plan_hash": ver.get("plan_hash"),
            "error": f"git diff failed: {diff_res.stderr.strip()}",
        }

    tokens = [t for t in diff_res.stdout.split("\0") if t != ""]
    idx = 0
    to_checkout: list[str] = []
    to_remove: list[str] = []
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if status.startswith("R") or status.startswith("C"):
            if idx + 1 >= len(tokens):
                break
            old_p = tokens[idx]
            new_p = tokens[idx + 1]
            idx += 2
            if status.startswith("R"):
                to_remove.append(new_p)
            to_checkout.append(old_p)
        else:
            if idx >= len(tokens):
                break
            fp = tokens[idx]
            idx += 1
            if status == "A":
                to_remove.append(fp)
            else:
                to_checkout.append(fp)

    # 2. If --force on a dirty tree, also revert tracked dirty files against target_ref.
    if dirty_lines and force:
        for line in dirty_lines:
            code = line[:2]
            if code == "??":
                continue  # leave untracked files alone
            path_part = line[3:]
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1]
            fp = path_part.strip().strip('"')
            if not fp:
                continue
            in_target = _run_git(repo_root, ["cat-file", "-e", f"{target_ref}:{fp}"])
            if in_target.returncode == 0:
                if fp not in to_checkout:
                    to_checkout.append(fp)
            else:
                if fp not in to_remove:
                    to_remove.append(fp)

    if to_remove:
        rm_res = _run_git(repo_root, ["rm", "-f", "--", *to_remove])
        if rm_res.returncode != 0:
            return {
                "ok": False,
                "rollback_status": "git_error",
                "session_key": sid,
                "plan_hash": ver.get("plan_hash"),
                "error": f"git rm failed: {rm_res.stderr.strip()}",
            }
        removed_files.extend(to_remove)

    if to_checkout:
        co_res = _run_git(repo_root, ["checkout", target_ref, "--", *to_checkout])
        if co_res.returncode != 0:
            return {
                "ok": False,
                "rollback_status": "git_error",
                "session_key": sid,
                "plan_hash": ver.get("plan_hash"),
                "error": f"git checkout failed: {co_res.stderr.strip()}",
            }
        reverted_files.extend(to_checkout)

    return {
        "ok": True,
        "rollback_status": "rolled_back",
        "session_key": sid,
        "plan_hash": ver.get("plan_hash"),
        "target_ref": target_ref,
        "reverted_files": reverted_files,
        "removed_files": removed_files,
    }
