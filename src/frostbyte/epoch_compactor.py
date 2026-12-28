"""EpochCompactor: compaction boundary detection, prompt building, and epoch pair construction."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any

from .tail_condenser import (
    COMPACT_FORMAT_VERSION,
    DEFAULT_COMPACT_KEEP_RECENT_TURNS,
    DEFAULT_COMPACT_SUMMARY_BUDGET,
    _COMPACT_ACK_TEXT,
    _ERROR_SIGNAL_RE,
    _WS_RE,
    _clean_user_request_text,
    _dumps,
    _extract_path_from_args,
    _extract_read_meta_from_response,
    _extract_read_range_from_args,
    _extract_response_text,
    _has_thought_signature,
    _norm_dedup_path,
    _resolve_mcp_tool,
    select_key_lines,
)
from .tool_policy import (
    EAGER_RESPONSE_TOOLS as _EAGER_RESPONSE_TOOL_NAMES,
    MITM_READ_TOOLS as _READ_TOOL_NAMES,
    WRITE_TOOLS as _WRITE_TOOL_NAMES,
    unwrap_tool_call as _unwrap_tool_call,
)

def measure_contents_breakdown(contents: list[Any]) -> dict[str, int]:
    """Measure wire character breakdown across thought signatures, thoughts, calls, responses, and text."""
    stats = {
        "total_chars": 0,
        "thought_signature_chars": 0,
        "thought_signature_count": 0,
        "thought_text_chars": 0,
        "function_call_chars": 0,
        "function_response_chars": 0,
        "text_chars": 0,
    }
    for msg in contents:
        stats["total_chars"] += len(_dumps(msg))
        if not isinstance(msg, dict):
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            for sig_key in ("thoughtSignature", "thought_signature"):
                sig = part.get(sig_key)
                if isinstance(sig, str) and sig:
                    stats["thought_signature_chars"] += len(sig)
                    stats["thought_signature_count"] += 1
            text_val = part.get("text")
            if isinstance(text_val, str):
                if part.get("thought") is True:
                    stats["thought_text_chars"] += len(text_val)
                else:
                    stats["text_chars"] += len(text_val)
            if "functionCall" in part:
                stats["function_call_chars"] += len(_dumps(part["functionCall"]))
            if "functionResponse" in part:
                stats["function_response_chars"] += len(_dumps(part["functionResponse"]))
    return stats


_CODEX_OPAQUE_MARKER_RE = re.compile(r"^\s*\[codex:[a-z0-9_]+\]\s*$", re.IGNORECASE)
_CODEX_HARNESS_WRAPPER_RE = re.compile(
    r"^\s*<(command_sessions|environment_context|codex_apps_client_time_context|"
    r"multi_agent_mode|multi_agent_role|permissions\s+instructions|"
    r"collaboration_mode|user_instructions|turn_aborted|skills_instructions)"
    r"(?:\s[^>]*)?>[\s\S]*</\1>\s*$",
    re.IGNORECASE,
)


def _is_codex_harness_injection(text: str) -> bool:
    """Return True if ``text`` is solely a Codex opaque item or harness wrapper block."""
    if _CODEX_OPAQUE_MARKER_RE.match(text):
        return True
    return bool(_CODEX_HARNESS_WRAPPER_RE.match(text))


def is_fresh_user_text_turn(msg: Any) -> bool:
    """Return True iff msg is a clean user text turn (no functionCall or functionResponse)."""
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    parts = msg.get("parts")
    if not isinstance(parts, list) or not parts:
        return False
    has_text = False
    for part in parts:
        if not isinstance(part, dict):
            return False
        if "functionResponse" in part or "functionCall" in part:
            return False
        if not part.get("thought") and isinstance(part.get("text"), str):
            stripped = part["text"].strip()
            if stripped and not _is_codex_harness_injection(stripped):
                has_text = True
    return has_text


def _has_function_response(msg: Any) -> bool:
    """Return True iff msg contains at least one functionResponse part (any role)."""
    if not isinstance(msg, dict):
        return False
    parts = msg.get("parts")
    return isinstance(parts, list) and any(
        isinstance(p, dict) and "functionResponse" in p for p in parts
    )


def _all_tool_calls_balanced(messages: list[Any]) -> bool:
    """Return True iff every functionCall in ``messages`` is matched by a subsequent functionResponse."""
    pending: list[tuple[str, str]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            return False
        parts = msg.get("parts")
        if not isinstance(parts, list):
            return False
        for part in parts:
            if not isinstance(part, dict):
                return False
            if "functionCall" in part:
                call = part["functionCall"]
                if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                    return False
                call_id = call.get("id")
                pending.append((call_id if isinstance(call_id, str) else "", call["name"]))
            if "functionResponse" in part:
                response = part["functionResponse"]
                if not isinstance(response, dict) or not isinstance(response.get("name"), str):
                    return False
                response_id = response.get("id")
                match = next(
                    (
                        idx for idx, (call_id, name) in enumerate(pending)
                        if name == response["name"]
                        and (not isinstance(response_id, str) or response_id == call_id)
                    ),
                    None,
                )
                if match is None:
                    return False
                pending.pop(match)
    return not pending


def _compute_prefix_call_balance(
    contents: list[Any],
) -> tuple[list[bool], list[int], int, int]:
    """Single O(N) pass computing prefix tool-call balance and ancient-unbalanced state.

    Returns ``(prefix_balanced, prefix_ancient_max_pos, max_unmatched_fc_pos, max_orphan_fr_pos)``:
    - ``prefix_balanced[idx]`` equals ``_all_tool_calls_balanced(contents[:idx])``.
    - ``prefix_ancient_max_pos[idx]`` is the largest message index of any unmatched
      ``functionCall`` in ``contents[:idx]`` (ignoring orphan ``functionResponse``),
      or ``-2`` when none exist or a malformed message/part was encountered.
    - ``max_unmatched_fc_pos`` is the largest index of any ``functionCall`` unmatched
      by the end of ``contents`` (``-1`` if none or if malformed).
    - ``max_orphan_fr_pos`` is the largest index of an orphan ``functionResponse``
      encountered while ``contents[:pos]`` was structurally valid (``-1`` if none).
    """
    n = len(contents)
    prefix_balanced = [False] * (n + 1)
    prefix_ancient_max_pos = [-2] * (n + 1)
    prefix_balanced[0] = True
    strict_valid = True
    strict_pending: list[tuple[str, str]] = []
    loose_valid = True
    loose_pending: list[tuple[int, str, str]] = []
    max_orphan_fr_pos = -1

    for pos, msg in enumerate(contents):
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
            strict_valid = False
            loose_valid = False
        else:
            for part in msg["parts"]:
                if not isinstance(part, dict):
                    strict_valid = False
                    loose_valid = False
                    break
                if "functionCall" in part:
                    call = part["functionCall"]
                    if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                        strict_valid = False
                        loose_valid = False
                        break
                    cid = call.get("id")
                    cid_str = cid if isinstance(cid, str) else ""
                    cname = call["name"]
                    if strict_valid:
                        strict_pending.append((cid_str, cname))
                    if loose_valid:
                        loose_pending.append((pos, cid_str, cname))
                if "functionResponse" in part:
                    resp = part["functionResponse"]
                    if not isinstance(resp, dict) or not isinstance(resp.get("name"), str):
                        strict_valid = False
                        loose_valid = False
                        break
                    rid = resp.get("id")
                    rname = resp["name"]
                    if strict_valid:
                        match = next(
                            (
                                i for i, (cid, cname) in enumerate(strict_pending)
                                if cname == rname and (not isinstance(rid, str) or rid == cid)
                            ),
                            None,
                        )
                        if match is None:
                            strict_valid = False
                        else:
                            strict_pending.pop(match)
                    if loose_valid:
                        match_l = next(
                            (
                                i for i, (_, cid, cname) in enumerate(loose_pending)
                                if cname == rname and (not isinstance(rid, str) or rid == cid)
                            ),
                            None,
                        )
                        if match_l is None:
                            max_orphan_fr_pos = pos
                        else:
                            loose_pending.pop(match_l)
        prefix_balanced[pos + 1] = strict_valid and not strict_pending
        prefix_ancient_max_pos[pos + 1] = loose_pending[-1][0] if (loose_valid and loose_pending) else -2

    max_unmatched_fc_pos = loose_pending[-1][0] if (loose_valid and loose_pending) else -1
    return prefix_balanced, prefix_ancient_max_pos, max_unmatched_fc_pos, max_orphan_fr_pos


def _is_complete_boundary_at(
    contents: list[Any],
    idx: int,
    prefix_balanced: list[bool] | None = None,
) -> bool:
    """O(1) equivalent of ``is_complete_compaction_boundary(contents[:idx + 1])``."""
    if idx < 2 or idx >= len(contents) or not is_fresh_user_text_turn(contents[idx]):
        return False
    previous = contents[idx - 1]
    if not isinstance(previous, dict) or previous.get("role") != "model":
        return False
    final_parts = previous.get("parts")
    if not isinstance(final_parts, list) or not any(
        isinstance(part, dict)
        and not part.get("thought")
        and isinstance(part.get("text"), str)
        and part["text"].strip()
        for part in final_parts
    ):
        return False
    if any(
        isinstance(part, dict) and ("functionCall" in part or "functionResponse" in part)
        for part in final_parts
    ):
        return False
    if prefix_balanced is not None:
        return prefix_balanced[idx]
    return _all_tool_calls_balanced(contents[:idx])


def is_complete_compaction_boundary(contents: list[Any]) -> bool:
    """Require a finished model answer and paired tool calls before a new user turn."""
    if len(contents) < 3:
        return False
    return _is_complete_boundary_at(contents, len(contents) - 1)


def _find_compaction_target(
    contents: list[Any],
    keep_recent_turns: int = DEFAULT_COMPACT_KEEP_RECENT_TURNS,
    *,
    prefix_balanced: list[bool] | None = None,
) -> int:
    """Pick the compaction split boundary before ``contents[-1]``.

    When ``keep_recent_turns > 0``, walks backward from ``len(contents) - 2`` to
    keep the latest ``N`` completed fresh user Q&A turns verbatim in the tail.
    Also handles consecutive trailing fresh user messages (e.g. user prompt
    followed by an injected ``<SYSTEM_MESSAGE>``) by anchoring at the first
    user message after the completed model turn.
    """
    n = len(contents)
    if n < 3:
        return 0
    keep = max(0, int(keep_recent_turns))
    if prefix_balanced is None and n >= 12:
        prefix_balanced, _, _, _ = _compute_prefix_call_balance(contents)

    if _is_complete_boundary_at(contents, n - 1, prefix_balanced):
        if keep == 0:
            return n - 1
        start_idx = n - 2
    elif is_fresh_user_text_turn(contents[-1]):
        anchor = 0
        for idx in range(n - 2, 0, -1):
            if not is_fresh_user_text_turn(contents[idx]):
                break
            if _is_complete_boundary_at(contents, idx, prefix_balanced):
                anchor = idx
                break
        if anchor == 0:
            return 0
        if keep == 0:
            return anchor
        start_idx = anchor - 1
    else:
        return 0

    valid: list[int] = []
    for idx in range(start_idx, 0, -1):
        if _is_complete_boundary_at(contents, idx, prefix_balanced):
            valid.append(idx)
            if len(valid) >= keep:
                return valid[-1]
    return valid[-1] if valid else 0


def _epoch_cache_key(
    raw_prefix_hash: str,
    model: str,
    context_config_hash: str = "",
    format_version: str = COMPACT_FORMAT_VERSION,
) -> str:
    """Compute a deterministic cache key for a compacted epoch bound to format version and model.

    ``context_config_hash`` is accepted for caller compatibility but excluded from the key
    so ``systemInstruction``/``tools`` drift or oscillation does not invalidate epochs or
    regress lookups to an older boundary.
    """
    payload = _dumps([format_version, model, raw_prefix_hash])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _legacy_epoch_cache_key(
    raw_prefix_hash: str,
    model: str,
    context_config_hash: str,
    format_version: str = COMPACT_FORMAT_VERSION,
) -> str:
    payload = _dumps([format_version, model, context_config_hash, raw_prefix_hash])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_EXTRACT_SYMBOL_RE = re.compile(
    r"^[ \t]*(?:async\s+def|def|class|function)\s+([A-Za-z_][A-Za-z0-9_]*)"
    r"|^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*="
    r"|^([A-Z][A-Z0-9_]{2,})\s*=",
    re.MULTILINE,
)


_SEARCH_SYMBOL_TOOLS = frozenset({
    "get_file_outline",
    "search_graph",
    "search_code",
    "grep_search",
    "find_by_name",
    "fb_search",
    "fb_batch_search",
    "ctx_search",
    "trace_path",
})
_LINE_PREFIX_RE = re.compile(r"^\s*\d+[:|]\s?")
_OUTLINE_LINE_RE = re.compile(
    r"^(?:def|async\s+def|class|method|function|struct|enum|interface|type|const)\s*\|\s*([A-Za-z_][A-Za-z0-9_.]*)"
)
_SEARCH_HIT_RE = re.compile(r"^([^\r\n:]{1,180}):(\d+):(.*)$")
_FROSTBYTE_OUTLINE_HDR_RE = re.compile(r"^\[frostbyte (?:outline|symbol):\s*([^\]\s]+)")
_CHAIN_DEPTH_RE = re.compile(r"\bchain_depth=(\d+)\b")

_VERIFY_CMD_RE = re.compile(
    r"(?i)(?:^|[\s;&|])(?:"
    r"pytest|py\.test|python\s+-m\s+(?:pytest|unittest)|unittest|nosetests|tox|nox|"
    r"cargo\s+(?:test|check|build)|go\s+(?:test|build|vet)|"
    r"npm\s+(?:test|run\s+(?:test|build|lint|typecheck|check))|"
    r"(?:yarn|pnpm)\s+(?:test|build|check)|vitest|jest|mocha|playwright|"
    r"ctest|cmake\s+--build|ninja|make\b|idf\.py\s+build|"
    r"mvn\s+(?:test|verify|package)|gradle\s+(?:test|check|build)|"
    r"dotnet\s+(?:test|build)|mypy|pyright|ruff\s+check|flake8|eslint|tsc\b"
    r")"
)
_VERIFY_EXIT0_RE = re.compile(
    r"(?im)(?:\bcommand\s+exited\s+with\s+code\s+0\b|"
    r"\bexit(?:ed)?(?:\s+with)?\s+code[:=\s]+0\b|"
    r"\breturncode[:=\s]+0\b|"
    r'"(?:exit_code|returncode|exitCode)"\s*:\s*0\b)'
)
_VERIFY_PASS_METRICS_RE = re.compile(
    r"(?im)(?:\b\d+\s+passed\b|\bRan\s+\d+\s+tests?\s+in\s+[\d.]+s\s*(?:\r?\n\s*OK\b)?|"
    r"\btest result:\s*ok\b|\bProject build complete\b|\bAll tests passed\b)"
)
_VERIFY_FAIL_RE = re.compile(
    r"(?im)(?:\bcommand\s+exited\s+with\s+code\s+[1-9]\d*\b|"
    r"\bexit(?:ed)?(?:\s+with)?\s+code[:=\s]+[1-9]\d*\b|"
    r"\breturncode[:=\s]+[1-9]\d*\b|"
    r'"(?:exit_code|returncode|exitCode)"\s*:\s*[1-9]\d*\b|'
    r"\b\d+\s+(?:failed|errors?)\b|\bFAILED\b|Traceback \(most recent call last\):|"
    r"\bAssertionError\b|\bfatal error:)"
)


def _extract_defined_symbols(raw: str, max_symbols: int = 8) -> list[str]:
    """Extract exact function/class/constant names defined in an edit or write payload."""
    seen: set[str] = set()
    out: list[str] = []
    for m in _EXTRACT_SYMBOL_RE.finditer(raw):
        sym = next((g for g in m.groups() if g), "")
        if sym and sym not in seen:
            seen.add(sym)
            out.append(sym)
            if len(out) >= max_symbols:
                break
    return out


def _add_read_sym(read_syms: dict[str, list[str]], path: str, sym: str, *, max_per_path: int = 12) -> None:
    p = (path or "").strip() or "_search"
    s = (sym or "").strip()
    if not s or len(s) > 80:
        return
    bucket = read_syms.setdefault(p, [])
    if s not in bucket and len(bucket) < max_per_path:
        bucket.append(s)


def _extract_read_symbols_by_path(
    resp_text: str,
    *,
    default_path: str = "",
    max_per_path: int = 12,
) -> dict[str, list[str]]:
    """Extract defined/referenced symbols from read_file, outline, and search responses."""
    out: dict[str, list[str]] = {}
    if not resp_text:
        return out

    cur_path = (default_path or "").strip()
    hdr_m = _FROSTBYTE_OUTLINE_HDR_RE.match(resp_text.lstrip())
    if hdr_m and not cur_path:
        cur_path = hdr_m.group(1).strip()

    cleaned_lines: list[str] = []
    for raw_ln in resp_text.splitlines()[:320]:
        ln = raw_ln.rstrip()
        if not ln:
            continue
        out_m = _OUTLINE_LINE_RE.match(ln.strip())
        if out_m:
            _add_read_sym(out, cur_path, out_m.group(1), max_per_path=max_per_path)
            continue
        hit_m = _SEARCH_HIT_RE.match(ln)
        if hit_m:
            hit_path = hit_m.group(1).strip()
            code_part = hit_m.group(3).lstrip()
            if hit_path and not hit_path.startswith(" ") and ("/" in hit_path or "\\" in hit_path or "." in hit_path):
                for sym in _extract_defined_symbols(code_part, max_symbols=4):
                    _add_read_sym(out, hit_path, sym, max_per_path=max_per_path)
                continue
        stripped_ln = _LINE_PREFIX_RE.sub("", ln, count=1)
        cleaned_lines.append(stripped_ln)

    if cleaned_lines:
        for sym in _extract_defined_symbols("\n".join(cleaned_lines), max_symbols=max_per_path):
            _add_read_sym(out, cur_path, sym, max_per_path=max_per_path)
    return out


def extract_compact_chain_depth(messages_or_text: Any) -> int:
    """Return the compaction epoch chain depth from a compaction pair or summary string."""
    if isinstance(messages_or_text, list):
        txt = _extract_compact_body_raw(messages_or_text)
    elif isinstance(messages_or_text, str):
        txt = messages_or_text
    else:
        return 0
    if not txt:
        return 0
    m = _CHAIN_DEPTH_RE.search(txt.splitlines()[0])
    if m:
        return max(1, int(m.group(1)))
    prior_hits = txt.count("## Prior Epoch State") + txt.count("## Consolidated Epoch Archive")
    return max(1, 1 + prior_hits)


def _extract_compact_body_raw(messages: list[Any]) -> str:
    if not messages or not isinstance(messages[0], dict):
        return ""
    parts = messages[0].get("parts") or []
    return "\n".join(
        p.get("text", "")
        for p in parts
        if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
    ).strip()


def consolidate_prior_epoch_state(
    prior_summary: str,
    *,
    budget: int,
    chain_depth: int,
) -> str:
    """Recursively consolidate multi-epoch prior state when chain depth > 3.

    Deduplicates file entries by path (preserving latest sha256 and merging syms/read_syms),
    retains root + latest goals, key decisions/root causes, and open tasks, while pruning
    superseded intermediate trial-and-error command logs.
    """
    prior_clean = (prior_summary or "").strip()
    if not prior_clean or budget <= 128:
        return prior_clean

    goals: list[str] = []
    decisions: list[str] = []
    ideas: list[str] = []
    constraints: list[str] = []
    open_tasks: list[str] = []
    commands: list[str] = []
    file_entries: dict[str, dict[str, Any]] = {}
    misc_lines: list[str] = []

    cur_bucket = "misc"
    _path_tick_re = re.compile(r"`([^`\r\n]+)`")
    _syms_re = re.compile(r"\b(read_syms|syms)=\[([^\]]+)\]")

    for raw_ln in prior_clean.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith("[FROSTBYTE_AUTO_COMPACT") or ln.startswith("Earlier turns were deterministically compacted"):
            continue
        low = ln.lower()
        if ln.startswith("## "):
            if "goal" in low or "request" in low:
                cur_bucket = "goals"
            elif "idea" in low or "usulan" in low or "proposal" in low:
                cur_bucket = "ideas"
            elif "constraint" in low or "larangan" in low:
                cur_bucket = "constraints"
            elif "file" in low or "symbol" in low:
                cur_bucket = "files"
            elif "decision" in low or "root cause" in low or "finding" in low or "conclusion" in low or "structured epoch memory" in low:
                cur_bucket = "decisions"
            elif "open" in low or "next" in low or "pending" in low:
                cur_bucket = "open"
            elif "command" in low or "tool outcome" in low:
                cur_bucket = "commands"
            elif "prior epoch" in low or "consolidated epoch" in low:
                cur_bucket = "misc"
            else:
                cur_bucket = "decisions"
            continue

        # Merge/dedup file lines even if nested inside Prior Epoch State,
        # but never let tagged [PROPOSED]/[IMPLEMENTED] decision bullets be absorbed into file_entries.
        is_tagged_decision = "[IMPLEMENTED]" in ln or "[PROPOSED" in ln
        if (
            not is_tagged_decision
            and (cur_bucket == "files" or "sha256:" in ln or "syms=[" in ln or "read_syms=[" in ln or ln.startswith("- Read files:"))
        ):
            pm = _path_tick_re.search(ln)
            if pm and not ln.startswith("- Read files:"):
                fpath = pm.group(1).strip()
                norm_p = _norm_dedup_path(fpath) or fpath
                rec = file_entries.setdefault(norm_p, {"line": ln, "syms": []})
                rec["line"] = ln
                for sm in _syms_re.finditer(ln):
                    for s in sm.group(2).split(","):
                        sc = s.strip()
                        if sc and sc not in rec["syms"]:
                            rec["syms"].append(sc)
                continue
            elif ln.startswith("- Read files:") or ln.startswith("- Symbol refs:"):
                file_entries[f"__reads_{len(file_entries)}"] = {"line": ln, "syms": []}
                continue

        if is_tagged_decision and cur_bucket in {"files", "misc"}:
            if "[PROPOSED" in ln and ln not in open_tasks:
                open_tasks.append(ln)
            elif ln not in decisions:
                decisions.append(ln)
            continue

        if cur_bucket == "goals":
            if ln not in goals:
                goals.append(ln)
        elif cur_bucket == "ideas":
            if ln not in ideas:
                ideas.append(ln)
        elif cur_bucket == "constraints":
            if ln not in constraints:
                constraints.append(ln)
        elif cur_bucket == "decisions":
            if "[PROPOSED" in ln:
                if ln not in open_tasks:
                    open_tasks.append(ln)
            elif "[open:" in ln:
                if ln not in ideas:
                    ideas.append(ln)
            elif ln not in decisions:
                decisions.append(ln)
        elif cur_bucket == "open":
            if ln not in open_tasks:
                open_tasks.append(ln)
        elif cur_bucket == "commands":
            if ln not in commands:
                commands.append(ln)
        else:
            if "[IMPLEMENTED]" in ln or "root cause" in low:
                if ln not in decisions:
                    decisions.append(ln)
            elif ln not in misc_lines:
                misc_lines.append(ln)

    out_lines: list[str] = [
        f"Consolidated across {max(1, chain_depth - 1)} prior epochs (intermediate trial-and-error logs pruned):"
    ]
    if ideas:
        out_lines.append("### Prior Ideas (protected)")
        for idea_ln in ideas:
            out_lines.append(idea_ln if idea_ln.startswith("- ") else f"- {idea_ln}")
    if constraints:
        out_lines.append("### Prior Constraints (protected)")
        for c_ln in constraints:
            out_lines.append(c_ln if c_ln.startswith("- ") else f"- {c_ln}")
    if goals:
        kept_goals = [goals[0], *goals[-2:]] if len(goals) > 3 else goals
        seen_g: set[str] = set()
        for g in kept_goals:
            if g not in seen_g:
                seen_g.add(g)
                out_lines.append(g if g.startswith("- ") else f"- Goal: {g}")
    if file_entries:
        out_lines.append("### Prior Files")
        for rec in list(file_entries.values())[-18:]:
            ln = rec["line"]
            if rec["syms"] and "syms=[" in ln:
                merged = ", ".join(rec["syms"][:12])
                ln = re.sub(r"\bsyms=\[[^\]]+\]", f"syms=[{merged}]", ln, count=1)
            out_lines.append(ln)
    if decisions:
        out_lines.append("### Prior Decisions")
        for d in decisions[-10:]:
            out_lines.append(d if d.startswith("- ") else f"- {d}")
    if commands:
        for c in commands[-4:]:
            out_lines.append(c if c.startswith("- ") else f"- {c}")
    if open_tasks:
        out_lines.append("### Prior Open & Proposed Tasks (keep [PROPOSED - NOT YET IMPLEMENTED] unless edited in new turns)")
        for o in open_tasks[-8:]:
            out_lines.append(o if o.startswith("- ") else f"- {o}")
    if len(out_lines) <= 2 and misc_lines:
        out_lines.extend(misc_lines[-8:])

    packed: list[str] = []
    used = 0
    for ln in out_lines:
        add = len(ln) + (1 if packed else 0)
        if used + add > budget:
            break
        packed.append(ln)
        used += add
    return "\n".join(packed) if packed else prior_clean[:budget]


def detect_verified_success_in_tail(
    contents: list[Any],
    *,
    start_idx: int = 0,
) -> dict[str, Any] | None:
    """Detect a recent verified test/build pass (exit code 0) following prior debugging noise."""
    n = len(contents)
    if n - start_idx < 6:
        return None

    pending_cmds: dict[str, tuple[int, str, bool]] = {}
    pending_cmd_queue: list[tuple[int, str, bool]] = []
    prior_failures = 0
    prior_writes = 0
    latest_pass: dict[str, Any] | None = None
    has_failure_after_pass = False

    for idx in range(start_idx, n):
        msg = contents[idx]
        if not isinstance(msg, dict):
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            fc = part.get("functionCall")
            if isinstance(fc, dict):
                name = str(fc.get("name", ""))
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                eff_name, _ = _resolve_mcp_tool(name, args)
                call_id = fc.get("id")
                if eff_name in _WRITE_TOOL_NAMES:
                    prior_writes += 1
                elif name in _EAGER_RESPONSE_TOOL_NAMES or eff_name in {"fb_execute", "ctx_execute"}:
                    cmd = ""
                    for ck in ("CommandLine", "command", "cmd", "script", "code"):
                        cv = args.get(ck)
                        if isinstance(cv, str) and cv.strip():
                            cmd = _WS_RE.sub(" ", cv.strip())[:160]
                            break
                    is_verify_cmd = bool(_VERIFY_CMD_RE.search(cmd))
                    entry = (idx, cmd or eff_name, is_verify_cmd)
                    if isinstance(call_id, str) and call_id:
                        pending_cmds[call_id] = entry
                    else:
                        pending_cmd_queue.append(entry)
                continue

            fr = part.get("functionResponse")
            if isinstance(fr, dict):
                name = str(fr.get("name", ""))
                call_id = fr.get("id")
                if name in _EAGER_RESPONSE_TOOL_NAMES or name == "call_mcp_tool" or name in {"fb_execute", "ctx_execute"}:
                    cmd_idx = idx - 1
                    cmd_label = name
                    is_verify_cmd = False
                    if isinstance(call_id, str) and call_id in pending_cmds:
                        cmd_idx, cmd_label, is_verify_cmd = pending_cmds.pop(call_id)
                    elif name in _EAGER_RESPONSE_TOOL_NAMES and pending_cmd_queue:
                        cmd_idx, cmd_label, is_verify_cmd = pending_cmd_queue.pop(0)
                    elif not (name in _EAGER_RESPONSE_TOOL_NAMES or name in {"fb_execute", "ctx_execute"}):
                        continue

                    resp_text = _extract_response_text(fr.get("response"), budget=4_000)
                    if not resp_text:
                        continue
                    has_fail = bool(_VERIFY_FAIL_RE.search(resp_text))
                    has_pass_metric = bool(_VERIFY_PASS_METRICS_RE.search(resp_text))
                    has_exit0 = bool(_VERIFY_EXIT0_RE.search(resp_text))
                    if has_fail:
                        prior_failures += 1
                        if latest_pass is not None:
                            has_failure_after_pass = True
                    elif (is_verify_cmd and has_exit0) or (has_pass_metric and (has_exit0 or not _ERROR_SIGNAL_RE.search(resp_text))):
                        latest_pass = {
                            "call_idx": cmd_idx,
                            "resp_idx": idx,
                            "cmd": cmd_label,
                            "prior_failures": prior_failures,
                            "prior_writes": prior_writes,
                        }
                        has_failure_after_pass = False

    if latest_pass is None or has_failure_after_pass:
        return None
    if int(latest_pass["resp_idx"]) < n - 6:
        return None
    if int(latest_pass["call_idx"]) <= start_idx + 2:
        return None
    if int(latest_pass["prior_failures"]) < 1 and int(latest_pass["prior_writes"]) < 2:
        return None
    return latest_pass


def _format_write_anchor(
    tool_name: str,
    path: str,
    args: dict[str, Any],
    *,
    prev_anchor: str = "",
) -> str:
    raw = ""
    for key in (
        "Content",
        "content",
        "Replacement",
        "replacement",
        "ReplacementContent",
        "CodeContent",
        "TargetContent",
    ):
        val = args.get(key)
        if isinstance(val, str) and val:
            raw = val
            break
    if not raw:
        edits_list = args.get("Edits") or args.get("edits") or args.get("ReplacementChunks")
        if isinstance(edits_list, list):
            chunks = [
                str(
                    item.get("Replacement")
                    or item.get("replacement")
                    or item.get("ReplacementContent")
                    or ""
                )
                for item in edits_list
                if isinstance(item, dict)
            ]
            raw = "\n".join(c for c in chunks if c)
    syms: list[str] = []
    if prev_anchor:
        m = re.search(r"\bsyms=\[([^\]]+)\]", prev_anchor)
        if m:
            for s in m.group(1).split(","):
                s_clean = s.strip()
                if s_clean and s_clean not in syms:
                    syms.append(s_clean)
    if raw:
        for s in _extract_defined_symbols(raw, max_symbols=8):
            if s not in syms:
                syms.append(s)
                if len(syms) >= 12:
                    break
    if not raw:
        syms_part = f" syms=[{', '.join(syms)}]" if syms else ""
        return f"- `{path}` ({tool_name}{syms_part})"
    lines = raw.splitlines()
    raw_bytes = len(raw.encode("utf-8"))
    sha8 = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    head = next((ln.strip() for ln in lines if ln.strip()), "")[:80]
    tail = next((ln.strip() for ln in reversed(lines) if ln.strip()), "")[:80]
    preview = head if (not tail or tail == head) else f"{head} ... {tail}"
    syms_part = f" syms=[{', '.join(syms)}]" if syms else ""
    return f"- `{path}` ({tool_name}, {len(lines)}L/{raw_bytes}B sha256:{sha8}{syms_part}) | `{preview}`"


def _format_call_preview(name: str, args: dict[str, Any], max_len: int = 120) -> str:
    if not args:
        return f"{name}()"
    preferred = (
        "Path", "path", "TargetFile", "AbsolutePath", "file",
        "CommandLine", "command", "cmd", "script",
        "Query", "query", "Pattern", "pattern", "SearchPath",
        "ToolName", "ServerName", "Url", "url", "Description", "Role",
    )
    parts: list[str] = []
    seen_keys: set[str] = set()
    for key in preferred:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            seen_keys.add(key)
            parts.append(f"{key}={_WS_RE.sub(' ', val.strip())[:70]}")
            if len(parts) >= 2:
                break
    if not parts:
        for key, val in args.items():
            if key in seen_keys:
                continue
            if isinstance(val, str) and val.strip():
                parts.append(f"{key}={_WS_RE.sub(' ', val.strip())[:70]}")
                break
            if isinstance(val, (int, float, bool)):
                parts.append(f"{key}={val}")
                break
    joined = ", ".join(parts)
    if len(joined) > max_len:
        joined = joined[: max(0, max_len - 1)] + "…"
    return f"{name}({joined})"


def _extract_compact_body(messages: list[Any]) -> str:
    """Extract the body of a stored compaction pair, stripping header & boilerplate."""
    if not messages or not isinstance(messages[0], dict):
        return ""
    parts = messages[0].get("parts") or []
    txt = "\n".join(
        p.get("text", "")
        for p in parts
        if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
    ).strip()
    if not txt:
        return ""
    lines = txt.splitlines()
    if lines and lines[0].startswith("[FROSTBYTE_AUTO_COMPACT"):
        lines = lines[1:]
    if lines and lines[0].startswith("Earlier turns were deterministically compacted"):
        lines = lines[1:]
    return "\n".join(lines).strip()


def _extract_compact_signals(segment: list[Any]) -> dict[str, Any]:
    """Collect deterministic signals from a completed history segment for compaction."""
    user_requests: list[str] = []
    writes: dict[str, str] = {}
    reads: list[str] = []
    reads_seen: set[str] = set()
    read_syms: dict[str, list[str]] = {}
    pending_cmds: dict[str, str] = {}
    pending_cmd_queue: list[str] = []
    pending_tools: dict[str, str] = {}
    pending_tool_queue: list[str] = []
    pending_read_meta: dict[str, tuple[str, str]] = {}
    pending_read_meta_queue: list[tuple[str, str, str]] = []
    commands: list[tuple[str, str]] = []
    tool_outcomes: list[tuple[str, str]] = []
    assistant_conclusions: list[str] = []

    for msg in segment:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        if is_fresh_user_text_turn(msg):
            txt = "\n".join(
                p["text"].strip() for p in parts
                if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str) and p["text"].strip()
            )
            cleaned_req = _clean_user_request_text(txt)
            if cleaned_req:
                user_requests.append(select_key_lines(cleaned_req, 360))
            continue

        has_tool_call = any(isinstance(p, dict) and "functionCall" in p for p in parts)
        has_tool_resp = _has_function_response(msg)
        model_text_parts: list[str] = []

        for part in parts:
            if not isinstance(part, dict):
                continue
            fc = part.get("functionCall")
            if isinstance(fc, dict):
                name = str(fc.get("name", ""))
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                eff_name, eff_args = _resolve_mcp_tool(name, args)
                call_id = fc.get("id")
                if eff_name in _WRITE_TOOL_NAMES:
                    path = _extract_path_from_args(eff_args)
                    if path:
                        prev_anchor = writes.pop(path, "")
                        writes[path] = _format_write_anchor(eff_name, path, eff_args, prev_anchor=prev_anchor)
                    elif isinstance(eff_args.get("edits"), list):
                        per_path_edits: dict[str, list[dict[str, Any]]] = {}
                        for ed in eff_args["edits"]:
                            if not isinstance(ed, dict):
                                continue
                            ed_path = str(ed.get("path") or ed.get("Path") or "").strip()
                            if ed_path:
                                per_path_edits.setdefault(ed_path, []).append(ed)
                        for ed_path, ed_items in per_path_edits.items():
                            prev_anchor = writes.pop(ed_path, "")
                            writes[ed_path] = _format_write_anchor(
                                eff_name,
                                ed_path,
                                {"edits": ed_items},
                                prev_anchor=prev_anchor,
                            )
                    label = _format_call_preview(name, args)
                elif eff_name in _READ_TOOL_NAMES or eff_name in _SEARCH_SYMBOL_TOOLS:
                    path = _extract_path_from_args(eff_args)
                    if not path:
                        for sk in ("SearchPath", "search_path", "DirectoryPath", "dir"):
                            sv = eff_args.get(sk)
                            if isinstance(sv, str) and sv.strip():
                                path = sv.strip()
                                break
                    if eff_name in _READ_TOOL_NAMES and path and path not in reads_seen:
                        reads_seen.add(path)
                        reads.append(path)
                    for sym_key in ("symbol", "Symbol", "node_id"):
                        sv = eff_args.get(sym_key)
                        if isinstance(sv, str) and sv.strip():
                            _add_read_sym(read_syms, path or "_search", sv.strip())
                    if isinstance(call_id, str) and call_id:
                        pending_read_meta[call_id] = (eff_name, path)
                    else:
                        pending_read_meta_queue.append((name, eff_name, path))
                    label = _format_call_preview(name, args)
                elif name in _EAGER_RESPONSE_TOOL_NAMES:
                    cmd = ""
                    for ck in ("CommandLine", "command", "cmd", "script"):
                        cv = args.get(ck)
                        if isinstance(cv, str) and cv.strip():
                            cmd = _WS_RE.sub(" ", cv.strip())[:140]
                            break
                    if isinstance(call_id, str) and call_id:
                        pending_cmds[call_id] = cmd or name
                    else:
                        pending_cmd_queue.append(cmd or name)
                    continue
                else:
                    label = _format_call_preview(name, args)
                if isinstance(call_id, str) and call_id:
                    pending_tools[call_id] = label
                else:
                    pending_tool_queue.append(label)
                continue

            fr = part.get("functionResponse")
            if isinstance(fr, dict):
                name = str(fr.get("name", ""))
                call_id = fr.get("id")
                if name in _EAGER_RESPONSE_TOOL_NAMES:
                    resp_text = _extract_response_text(fr.get("response"), budget=260)
                    out_summary = select_key_lines(resp_text, 260) if resp_text else "(empty)"
                    if isinstance(call_id, str) and call_id in pending_cmds:
                        cmd_label = pending_cmds.pop(call_id)
                    elif pending_cmd_queue:
                        cmd_label = pending_cmd_queue.pop(0)
                    else:
                        cmd_label = name
                    commands.append((cmd_label, _WS_RE.sub(" ", out_summary.strip())[:240]))
                    if resp_text and _FROSTBYTE_OUTLINE_HDR_RE.match(resp_text.lstrip()):
                        for rpath, rsyms in _extract_read_symbols_by_path(resp_text).items():
                            for rs in rsyms:
                                _add_read_sym(read_syms, rpath, rs)
                else:
                    if isinstance(call_id, str) and call_id in pending_tools:
                        tool_label = pending_tools.pop(call_id)
                    elif pending_tool_queue:
                        tool_label = pending_tool_queue.pop(0)
                    else:
                        tool_label = name
                    read_eff_name = ""
                    read_path = ""
                    if isinstance(call_id, str) and call_id in pending_read_meta:
                        read_eff_name, read_path = pending_read_meta.pop(call_id)
                    elif pending_read_meta_queue and (
                        pending_read_meta_queue[0][0] == name
                        or name in _READ_TOOL_NAMES
                        or name in _SEARCH_SYMBOL_TOOLS
                    ):
                        _, read_eff_name, read_path = pending_read_meta_queue.pop(0)
                    elif name in _READ_TOOL_NAMES or name in _SEARCH_SYMBOL_TOOLS:
                        read_eff_name = name

                    is_read_or_search = read_eff_name in _READ_TOOL_NAMES or read_eff_name in _SEARCH_SYMBOL_TOOLS
                    resp_text = _extract_response_text(
                        fr.get("response"), budget=16_000 if is_read_or_search else 260
                    )
                    if is_read_or_search and resp_text:
                        if not read_path and read_eff_name in _READ_TOOL_NAMES:
                            meta_path, _ = _extract_read_meta_from_response(fr.get("response"))
                            if meta_path:
                                read_path = meta_path
                                if meta_path not in reads_seen:
                                    reads_seen.add(meta_path)
                                    reads.append(meta_path)
                        if len(read_syms) < 30:
                            for rpath, rsyms in _extract_read_symbols_by_path(
                                resp_text, default_path=read_path
                            ).items():
                                for rs in rsyms:
                                    _add_read_sym(read_syms, rpath, rs)

                    if name in _READ_TOOL_NAMES or name in _WRITE_TOOL_NAMES:
                        if resp_text and _ERROR_SIGNAL_RE.search(resp_text):
                            err_summary = select_key_lines(resp_text, 200)
                            tool_outcomes.append((tool_label, _WS_RE.sub(" ", err_summary.strip())[:200]))
                    else:
                        out_summary = select_key_lines(resp_text, 220) if resp_text else "(empty)"
                        tool_outcomes.append((tool_label, _WS_RE.sub(" ", out_summary.strip())[:220]))
                continue

            if (
                role == "model"
                and not has_tool_call
                and not has_tool_resp
                and not part.get("thought")
                and isinstance(part.get("text"), str)
            ):
                txt = part["text"].strip()
                if txt:
                    model_text_parts.append(txt)

        if model_text_parts:
            assistant_conclusions.append(select_key_lines("\n".join(model_text_parts), 750))

    return {
        "user_requests": user_requests,
        "writes": list(writes.values()),
        "write_paths": list(writes.keys()),
        "reads": reads,
        "read_syms": read_syms,
        "commands": commands,
        "tool_outcomes": tool_outcomes,
        "assistant_conclusions": assistant_conclusions,
    }


_IMPLEMENTED_TAG_RE = re.compile(r"\[IMPLEMENTED\]", re.IGNORECASE)
_PROPOSED_TAG_RE = re.compile(r"\[PROPOSED(?:\s*-\s*NOT\s+YET\s+IMPLEMENTED)?\]", re.IGNORECASE)
_FILE_REF_RE = re.compile(
    r"`([^`\r\n]+?\.[A-Za-z0-9]{1,8}(?:#L\d+(?:-L\d+)?)?)`"
    r"|\[[^\]\r\n]*\]\((?:file:///)?([^()\r\n]+?\.[A-Za-z0-9]{1,8})(?:#L\d+(?:-L\d+)?)?\)"
)
_ITEM_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}")
_STOP_ITEM_TOKENS = frozenset({
    "implemented", "proposed", "not", "yet", "verified", "modified", "file", "files",
    "the", "and", "for", "with", "via", "into", "from", "that", "this", "only",
    "all", "still", "pending", "open", "item", "items", "none", "read", "prior",
})


def _extract_line_file_refs(line: str) -> list[str]:
    refs: list[str] = []
    for m in _FILE_REF_RE.finditer(line):
        raw = (m.group(1) or m.group(2) or "").strip()
        if not raw:
            continue
        raw = raw.split("#", 1)[0].replace("%20", " ")
        norm = _norm_dedup_path(raw)
        if norm and norm not in refs:
            refs.append(norm)
    return refs


def _extract_item_title_and_tokens(line: str) -> tuple[str, set[str]]:
    clean = _IMPLEMENTED_TAG_RE.sub(" ", line)
    clean = _PROPOSED_TAG_RE.sub(" ", clean)
    clean = re.sub(r"^\s*(?:[-*]|\d+[.)])\s*", "", clean)
    clean = clean.replace("**", "").replace("`", "")
    title = clean.split(":", 1)[0].strip().lower()
    tokens = {
        tok
        for tok in _ITEM_TOKEN_RE.findall(clean.lower())
        if tok not in _STOP_ITEM_TOKENS
    }
    return title, tokens


def _extract_tagged_items(text: str) -> tuple[list[str], list[str]]:
    impl: list[str] = []
    prop: list[str] = []
    for raw_ln in (text or "").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if _PROPOSED_TAG_RE.search(ln):
            prop.append(ln)
        elif _IMPLEMENTED_TAG_RE.search(ln):
            impl.append(ln)
    return impl, prop


def _extract_prior_modified_paths(prior_summary: str) -> set[str]:
    paths: set[str] = set()
    in_files_sec = False
    for raw_ln in (prior_summary or "").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        low = ln.lower()
        if ln.startswith("## ") or ln.startswith("### "):
            in_files_sec = ("file" in low and ("modified" in low or "prior files" in low))
            continue
        if in_files_sec:
            if ln.startswith("- Read files:") or ln.startswith("- Symbol refs:") or "read-only" in low or "modified files: none" in low:
                continue
            if "[PROPOSED" in ln:
                continue
            for ref in _extract_line_file_refs(ln):
                paths.add(ref)
                paths.add(ref.rsplit("/", 1)[-1].lower())
    return paths


def _item_matches_prior(line: str, prior_lines: list[str]) -> bool:
    if not prior_lines:
        return False
    title, toks = _extract_item_title_and_tokens(line)
    if not title and not toks:
        return False
    for pln in prior_lines:
        ptitle, ptoks = _extract_item_title_and_tokens(pln)
        if title and ptitle and len(title) >= 6 and (title in ptitle or ptitle in title):
            return True
        if toks and ptoks:
            shared = toks & ptoks
            min_len = min(len(toks), len(ptoks))
            union_len = len(toks | ptoks)
            if len(shared) >= 2 and min_len > 0 and (len(shared) / min_len) >= 0.55:
                return True
            if len(shared) >= 4 and union_len > 0 and (len(shared) / union_len) >= 0.45:
                return True
    return False


def _sanitize_llm_compaction_summary_with_stats(
    summary_text: str,
    *,
    segment: list[Any] | None = None,
    prior_summary: str | None = None,
) -> tuple[str, int]:
    """Deterministically downgrade ungrounded ``[IMPLEMENTED]`` tags based on actual tool writes."""
    text = (summary_text or "").strip()
    if not text or segment is None:
        return text, 0

    signals = _extract_compact_signals(segment)
    raw_write_paths = signals.get("write_paths") or []
    seg_write_norms = {_norm_dedup_path(p) for p in raw_write_paths if isinstance(p, str) and p.strip()}
    seg_write_bases = {p.rsplit("/", 1)[-1].lower() for p in seg_write_norms if p}

    prior_clean = (prior_summary or "").strip()
    prior_impl, prior_prop = _extract_tagged_items(prior_clean)
    has_prior_tags = bool(prior_impl or prior_prop)
    prior_legacy_mod_paths = (
        _extract_prior_modified_paths(prior_clean) if (prior_clean and not has_prior_tags) else set()
    )

    def _refs_overlap(refs: list[str], target_set: set[str], target_bases: set[str] | None = None) -> bool:
        for r in refs:
            base = r.rsplit("/", 1)[-1].lower()
            if r in target_set or base in target_set:
                return True
            if target_bases is not None and base in target_bases:
                return True
        return False

    downgraded = 0
    out_lines: list[str] = []
    saw_files_heading = False
    files_heading_idx = -1
    has_read_only_note = False

    for raw_ln in text.splitlines():
        ln = raw_ln
        low = ln.lower()
        if "modified files: none" in low or "read-only" in low or "0 write-tool" in low:
            has_read_only_note = True
        if _IMPLEMENTED_TAG_RE.search(ln):
            refs = _extract_line_file_refs(ln)
            matches_prop = _item_matches_prior(ln, prior_prop)
            matches_impl = _item_matches_prior(ln, prior_impl)
            written_in_seg = (
                bool(seg_write_norms)
                and (not refs or _refs_overlap(refs, seg_write_norms, seg_write_bases))
            )
            keep_implemented = False
            if matches_prop:
                # Never auto-upgrade a prior [PROPOSED] item unless a write tool in this segment touched its file(s).
                keep_implemented = bool(seg_write_norms) and bool(refs) and _refs_overlap(refs, seg_write_norms, seg_write_bases)
            elif matches_impl:
                keep_implemented = True
            elif not seg_write_norms:
                if prior_legacy_mod_paths and refs and _refs_overlap(refs, prior_legacy_mod_paths):
                    keep_implemented = True
                else:
                    keep_implemented = False
            else:
                if not refs:
                    keep_implemented = True
                else:
                    keep_implemented = _refs_overlap(refs, seg_write_norms, seg_write_bases) or (
                        bool(prior_legacy_mod_paths) and _refs_overlap(refs, prior_legacy_mod_paths)
                    )

            if not keep_implemented:
                ln = _IMPLEMENTED_TAG_RE.sub("[PROPOSED - NOT YET IMPLEMENTED]", ln)
                downgraded += 1

        out_lines.append(ln)
        if not saw_files_heading and re.match(r"^\s*#{1,3}\s+Exact Files & Symbols Modified", ln, re.IGNORECASE):
            saw_files_heading = True
            files_heading_idx = len(out_lines) - 1

    if (
        saw_files_heading
        and files_heading_idx >= 0
        and not seg_write_norms
        and not prior_impl
        and not prior_legacy_mod_paths
        and not has_read_only_note
    ):
        out_lines.insert(
            files_heading_idx + 1,
            "- Modified files: none (read-only / analysis segment; files listed below were read/inspected only).",
        )

    return "\n".join(out_lines), downgraded


def sanitize_llm_compaction_summary(
    summary_text: str,
    *,
    segment: list[Any] | None = None,
    prior_summary: str | None = None,
) -> str:
    """Downgrade ungrounded ``[IMPLEMENTED]`` tags when no matching file writes occurred."""
    sanitized, _ = _sanitize_llm_compaction_summary_with_stats(
        summary_text,
        segment=segment,
        prior_summary=prior_summary,
    )
    return sanitized


def _pack_section(title: str, items: list[str], budget: int) -> str:
    if budget <= len(title) + 8 or not items:
        return ""
    lines = [title]
    used = len(title)
    omitted = 0
    for idx, item in enumerate(items):
        candidate = f"\n{item}"
        if used + len(candidate) > budget:
            omitted = len(items) - idx
            break
        lines.append(item)
        used += len(candidate)
    if omitted > 0:
        note = f"\n[+{omitted} more omitted]"
        if used + len(note) <= budget:
            lines.append(note.lstrip("\n"))
    return "\n".join(lines)


_SKILL_FRONTMATTER_RE = re.compile(r"^---\s*\n.*?^name:\s*([A-Za-z0-9_.-]+)\b", re.MULTILINE | re.DOTALL)


def extract_skill_name_from_path(path: str) -> str | None:
    """Return skill name if ``path`` points to a ``.../skills/<name>/SKILL.md`` file."""
    norm = str(path or "").replace("\\", "/").strip()
    if not norm.lower().endswith("/skill.md") and norm.lower() != "skill.md":
        return None
    parts = [p for p in norm.split("/") if p]
    if len(parts) >= 2 and parts[-1].lower() == "skill.md":
        return parts[-2]
    return "skill"


def prune_idle_skill_messages(
    messages: list[Any],
    *,
    recent_tail: list[Any] | None = None,
) -> tuple[list[Any], list[str]]:
    """Replace stale ``SKILL.md`` tool responses not referenced in ``recent_tail``."""
    tail = recent_tail if recent_tail is not None else messages[-2:]
    tail_blob = " ".join(
        str(part.get("text") or "")
        for msg in tail
        if isinstance(msg, dict)
        for part in (msg.get("parts") or [])
        if isinstance(part, dict)
    ).lower()

    pruned_names: list[str] = []
    call_skill_by_id: dict[str, str] = {}
    out_msgs: list[Any] = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            out_msgs.append(msg)
            continue
        is_tail_window = recent_tail is None and idx >= max(0, len(messages) - 2)
        parts = msg.get("parts") or []
        new_parts: list[Any] = []
        changed = False
        for part in parts:
            if not isinstance(part, dict):
                new_parts.append(part)
                continue
            fc = part.get("functionCall")
            if isinstance(fc, dict):
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                path = str(args.get("Path") or args.get("path") or args.get("AbsolutePath") or args.get("file_path") or "")
                skill_name = extract_skill_name_from_path(path)
                if skill_name:
                    call_id = str(fc.get("id") or fc.get("name") or "")
                    if call_id:
                        call_skill_by_id[call_id] = skill_name
                new_parts.append(part)
                continue
            fr = part.get("functionResponse")
            if isinstance(fr, dict) and not is_tail_window:
                resp_text = _extract_response_text(fr.get("response"), budget=4096)
                fr_id = str(fr.get("id") or fr.get("name") or "")
                skill_name = call_skill_by_id.get(fr_id)
                if not skill_name and len(resp_text) > 500:
                    m = _SKILL_FRONTMATTER_RE.match(resp_text.lstrip())
                    if m and "skill" in resp_text[:600].lower():
                        skill_name = m.group(1)
                if skill_name and skill_name.lower() not in tail_blob and len(resp_text) > 300:
                    new_fr = dict(fr)
                    new_fr["response"] = {
                        "output": f"[frostbyte] Pruned idle skill '{skill_name}' (re-read SKILL.md if needed)."
                    }
                    new_part = dict(part)
                    new_part["functionResponse"] = new_fr
                    new_parts.append(new_part)
                    changed = True
                    if skill_name not in pruned_names:
                        pruned_names.append(skill_name)
                    continue
            new_parts.append(part)
        if changed:
            new_msg = dict(msg)
            new_msg["parts"] = new_parts
            out_msgs.append(new_msg)
        else:
            out_msgs.append(msg)
    return out_msgs, pruned_names


def build_compaction_pair(
    segment: list[Any],
    *,
    budget: int = DEFAULT_COMPACT_SUMMARY_BUDGET,
    single_user_message: bool = False,
    prior_summary: str | None = None,
    raw_segment: list[Any] | None = None,
    prune_idle_skills: bool = True,
    chain_depth: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Deterministically compact completed history into a clean (user, model) pair within budget."""
    budget = max(512, int(budget))
    stats_segment = raw_segment if raw_segment is not None else segment
    breakdown = measure_contents_breakdown(stats_segment)
    signals = _extract_compact_signals(segment)
    prior_clean = (prior_summary or "").strip()
    if chain_depth is not None:
        eff_depth = max(1, int(chain_depth))
    elif prior_clean:
        eff_depth = max(2, extract_compact_chain_depth(prior_clean) + 1)
    else:
        eff_depth = 1

    header = (
        f"[FROSTBYTE_AUTO_COMPACT format={COMPACT_FORMAT_VERSION} chain_depth={eff_depth} "
        f"compacted_messages={len(stats_segment)} raw_chars={breakdown['total_chars']} "
        f"thought_sig_chars={breakdown['thought_signature_chars']}]\n"
        "Earlier turns were deterministically compacted to drop stale thought signatures; "
        "files on disk can be re-read verbatim if exact contents are needed."
    )

    # Prioritize first + latest user requests and recent assistant conclusions.
    reqs = signals["user_requests"]
    if len(reqs) > 10:
        reqs = [reqs[0], *reqs[-9:]]
    if len(reqs) > 1:
        reqs = [reqs[-1], reqs[0], *reversed(reqs[1:-1])]
    req_items = [f"- {r}" for r in reqs]

    write_items = list(reversed(signals["writes"]))
    read_syms: dict[str, list[str]] = signals.get("read_syms") or {}
    reads_filtered = [
        p for p in signals["reads"]
        if not (prune_idle_skills and extract_skill_name_from_path(p))
    ]
    reads_set = set(reads_filtered)
    if reads_filtered:
        read_parts = []
        for p in reads_filtered[-20:]:
            syms = read_syms.get(p) or []
            if syms:
                read_parts.append(f"`{p}` (read_syms=[{', '.join(syms[:8])}])")
            else:
                read_parts.append(f"`{p}`")
        write_items = [*write_items, "- Read files: " + ", ".join(read_parts)]
    extra_sym_refs = [
        (p, syms)
        for p, syms in read_syms.items()
        if syms and p not in reads_set and not (prune_idle_skills and extract_skill_name_from_path(p))
    ]
    if extra_sym_refs:
        ref_parts = [f"`{p}` (read_syms=[{', '.join(syms[:8])}])" for p, syms in extra_sym_refs[-10:]]
        write_items = [*write_items, "- Symbol refs: " + ", ".join(ref_parts)]

    cmd_items = [f"- `{cmd}` -> {out}" for cmd, out in reversed(signals["commands"][-15:])]
    tool_items = [f"- `{tool}` -> {out}" for tool, out in reversed(signals["tool_outcomes"][-15:])]
    conc_items = [f"- {c}" for c in reversed(signals["assistant_conclusions"][-6:])]

    from .epoch_memory import (
        extract_memory_from_contents,
        extract_structured_memory,
        has_meaningful_memory,
        merge_epoch_memory,
        render_epoch_memory_block,
    )

    # Extract structured epoch memory (ideas, decisions, constraints, hashes, numbers, files)
    # and protect it from budget truncation. Narrative/tool logs yield space first.
    epoch_mem = extract_memory_from_contents(segment)
    if prior_clean:
        epoch_mem = merge_epoch_memory(extract_structured_memory(prior_clean, source="prior_epoch"), epoch_mem)
    mem_block = (
        render_epoch_memory_block(epoch_mem, revision=eff_depth, max_chars=max(1200, int(budget * 0.55)))
        if has_meaningful_memory(epoch_mem)
        else ""
    )

    rem = max(0, budget - len(header) - (len(mem_block) + 4 if mem_block else 0))
    sections_spec: list[tuple[str, list[str], int]] = []
    if prior_clean:
        if eff_depth > 3:
            consolidated = consolidate_prior_epoch_state(
                prior_clean,
                budget=max(256, int(rem * 0.32)),
                chain_depth=eff_depth,
            )
            prior_lines = [ln for ln in consolidated.splitlines() if ln.strip()]
            sections_spec.append((f"## Consolidated Epoch Archive (epochs 1..{eff_depth - 1})", prior_lines, int(rem * 0.32)))
            new_rem = int(rem * 0.68)
        else:
            prior_lines = [ln for ln in prior_clean.splitlines() if ln.strip()]
            sections_spec.append(("## Prior Epoch State", prior_lines, int(rem * 0.35)))
            new_rem = int(rem * 0.65)
    else:
        new_rem = rem

    sections_spec.extend([
        ("## User Requests", req_items, int(new_rem * 0.25)),
        ("## Files Modified & Read", write_items, int(new_rem * 0.30)),
        ("## Commands & Outcomes", cmd_items, int(new_rem * 0.20)),
        ("## Tool Outcomes", tool_items, int(new_rem * 0.15)),
        ("## Recent Assistant Conclusions", conc_items, rem),
    ])
    parts_out = [header]
    if mem_block:
        parts_out.append(f"## Structured Epoch Memory (Protected)\n{mem_block}")
    protected_len = len("\n\n".join(parts_out))
    remaining_total = max(0, budget - protected_len)
    narrative_parts: list[str] = []
    for title, items, share in sections_spec:
        if remaining_total <= 32:
            break
        sec = _pack_section(title, items, min(share, remaining_total - 2))
        if sec:
            narrative_parts.append(sec)
            remaining_total -= len(sec) + 2

    # Never slice off the protected structured memory block. If total exceeds budget,
    # drop trailing narrative sections first while preserving header + structured memory intact.
    while narrative_parts and len("\n\n".join([*parts_out, *narrative_parts])) > budget:
        narrative_parts.pop()
    summary_text = "\n\n".join([*parts_out, *narrative_parts])

    pair = (
        [{"role": "user", "parts": [{"text": summary_text}]}]
        if single_user_message
        else [
            {"role": "user", "parts": [{"text": summary_text}]},
            {"role": "model", "parts": [{"text": _COMPACT_ACK_TEXT}]},
        ]
    )
    out_chars = sum(len(_dumps(m)) for m in pair)
    stats = {
        "raw_chars": breakdown["total_chars"],
        "out_chars": out_chars,
        "thought_signature_chars": breakdown["thought_signature_chars"],
        "thought_signature_count": breakdown["thought_signature_count"],
    }
    return pair, stats


def build_llm_compaction_prompt(
    segment: list[Any],
    *,
    budget: int = DEFAULT_COMPACT_SUMMARY_BUDGET,
    max_input_chars: int = 64_000,
    prior_summary: str | None = None,
    raw_segment: list[Any] | None = None,
    prune_idle_skills: bool = True,
    chain_depth: int | None = None,
) -> str:
    """Build a compact prompt for a small LLM to summarize ``segment`` into a structured handoff."""
    budget = max(512, int(budget))
    det_pair, _ = build_compaction_pair(
        segment,
        budget=min(budget, 9_000),
        prior_summary=None,
        raw_segment=raw_segment,
        prune_idle_skills=prune_idle_skills,
    )
    det_summary = det_pair[0]["parts"][0]["text"]
    seg_signals = _extract_compact_signals(segment)
    write_paths = seg_signals.get("write_paths") or []
    if write_paths:
        write_ledger = (
            f"Write-tool edits in this segment ({len(write_paths)} files): "
            + ", ".join(f"`{p}`" for p in write_paths[:24])
            + " — ONLY changes to these files (or items already marked `[IMPLEMENTED]` in Prior State Handoff) may be tagged `[IMPLEMENTED]`."
        )
    else:
        write_ledger = (
            "Write-tool edits in this segment: NONE (0 edit_file/write_file/fb_apply_edits calls — "
            "this segment is READ-ONLY / ANALYSIS / DISCUSSION ONLY). Any new idea, proposal, or recommendation "
            "from this segment MUST be tagged `[PROPOSED - NOT YET IMPLEMENTED]`, NEVER `[IMPLEMENTED]`."
        )
    _, prior_prop_items = _extract_tagged_items(prior_summary or "")
    if prior_prop_items:
        prop_preview = "\n".join(f"  - {item[:220]}" for item in prior_prop_items[-10:])
        write_ledger += (
            "\nPrior `[PROPOSED - NOT YET IMPLEMENTED]` items (MUST remain `[PROPOSED - NOT YET IMPLEMENTED]` "
            "unless a write tool in this segment actually modified their target file):\n"
            f"{prop_preview}"
        )

    snippets: list[str] = []
    for idx, msg in enumerate(segment):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "user")
        for part in msg.get("parts") or []:
            if not isinstance(part, dict):
                continue
            fc = part.get("functionCall")
            if isinstance(fc, dict):
                name = str(fc.get("name", ""))
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                snippets.append(f"[{idx}:{role}:call] {_format_call_preview(name, args, max_len=500)}")
                continue
            fr = part.get("functionResponse")
            if isinstance(fr, dict):
                name = str(fr.get("name", ""))
                resp_text = _extract_response_text(fr.get("response"), budget=1_200)
                out = select_key_lines(resp_text, 900) if resp_text else "(empty)"
                snippets.append(f"[{idx}:{role}:result:{name}] {_WS_RE.sub(' ', out.strip())[:960]}")
                continue
            txt = part.get("text")
            if isinstance(txt, str) and txt.strip():
                if part.get("thought"):
                    snippets.append(f"[{idx}:{role}:thought] {_WS_RE.sub(' ', txt.strip())[:480]}")
                else:
                    clean_txt = _clean_user_request_text(txt) if role == "user" else txt.strip()
                    if clean_txt:
                        if len(clean_txt) > 2400:
                            excerpt = (
                                f"{clean_txt[:1400]}\n...[truncated {len(clean_txt) - 2300}c]...\n{clean_txt[-900:]}"
                            )
                        else:
                            excerpt = clean_txt
                        snippets.append(f"[{idx}:{role}] {excerpt}")

    total_snippet_chars = sum(len(s) + 1 for s in snippets)
    if total_snippet_chars <= max_input_chars:
        transcript = "\n".join(snippets)
    else:
        head_budget = max(512, int(max_input_chars * 0.25))
        tail_budget = max(512, max_input_chars - head_budget - 64)
        head_lines: list[str] = []
        head_used = 0
        head_idx = 0
        for s in snippets:
            if head_used + len(s) + 1 > head_budget:
                break
            head_lines.append(s)
            head_used += len(s) + 1
            head_idx += 1
        tail_lines: list[str] = []
        tail_used = 0
        for s in reversed(snippets[head_idx:]):
            if tail_used + len(s) + 1 > tail_budget:
                break
            tail_lines.append(s)
            tail_used += len(s) + 1
        tail_lines.reverse()
        omitted = len(snippets) - len(head_lines) - len(tail_lines)
        marker = f"... [{omitted} earlier excerpts omitted to preserve recency] ..."
        transcript = "\n".join([*head_lines, marker, *tail_lines])

    skill_clause = (
        " Drop loaded SKILL.md bodies/instructions from earlier turns unless actively required for an open task."
        if prune_idle_skills
        else ""
    )
    sections_guide = (
        "Structure the handoff with clear markdown headings and dense, concrete technical bullets (avoid vague one-liners; "
        "use the character budget to preserve specifics so a fresh model can resume without re-reading files):\n"
        "- **User Goals & Constraints**: active objectives, explicit user preferences, and scope rules.\n"
        "- **Root Causes, Findings & Metrics**: exact bug causes, error messages, audit findings, timings, byte/token counts, and thresholds.\n"
        "- **Architectural & Design Decisions**: chosen approach, rationale (why), and rejected alternatives; tag each item as `[IMPLEMENTED]` or `[PROPOSED - NOT YET IMPLEMENTED]` based ONLY on actual write-tool calls (`edit_file`/`write_file`/`fb_apply_edits`). If a segment has 0 write-tool calls, NEVER tag any new proposal or brainstorm as `[IMPLEMENTED]`. Keep prior `[PROPOSED - NOT YET IMPLEMENTED]` items as `[PROPOSED - NOT YET IMPLEMENTED]` unless a write tool in the new turns modified their target file (NEVER output both tags on one item).\n"
        "- **Exact Files & Symbols Modified / Verified**: separate `Modified:` vs `Read/Inspected only:` (if 0 write-tool calls ran in this segment, explicitly write `Modified: none (read-only)`). List full paths, exact function/class/constant names, and concrete before -> after behavior. ONLY copy symbol names literally present in `Extracted Signals` (`syms=[...]`), `Conversation Excerpts`, or `Prior State Handoff` — NEVER guess, paraphrase, or invent symbol names from memory. NEVER promote planned/discussed ideas into modified files.\n"
        "- **Command, Test & Tool Outcomes**: exact commands run, exit codes, pass/fail counts, and live verification vs unverified items.\n"
        "- **Open Tasks & Next Steps**: pending work, blockers, exact next commands, and ALL `[PROPOSED - NOT YET IMPLEMENTED]` ideas not yet written to code."
    )
    grounding_clause = (
        " Strictly distinguish IMPLEMENTED & VERIFIED changes from PROPOSED/PLANNED ideas; "
        "never state a feature or edit was implemented unless actual file-edit tool calls or tool outputs confirm it; "
        "never paraphrase or invent function/class/constant names—copy exact identifiers verbatim from `syms=[...]`, `read_syms=[...]`, or tool calls."
    )
    prior_clean = (prior_summary or "").strip()
    if prior_clean:
        eff_depth = max(2, int(chain_depth)) if chain_depth is not None else max(2, extract_compact_chain_depth(prior_clean) + 1)
        if eff_depth > 3:
            prior_block = consolidate_prior_epoch_state(
                prior_clean,
                budget=max(1_200, int(budget * 0.45)),
                chain_depth=eff_depth,
            )
            prior_heading = f"### Prior State Handoff (Consolidated Epochs 1..{eff_depth - 1})"
            chain_clause = (
                f" Prior State spans {eff_depth - 1} compacted epochs: fold older completed epochs into a concise "
                "archived block while keeping active goals, exact paths/symbols (`syms`/`read_syms`), root causes, decisions, and open tasks verbatim."
            )
        else:
            prior_block = prior_clean
            prior_heading = "### Prior State Handoff"
            chain_clause = ""
        return (
            "Update the Prior State Handoff with the new turns below into a comprehensive, factual state handoff "
            f"(strictly under {budget} characters). Preserve concrete details (paths, symbols, root causes, metrics, "
            "decisions, and verified command outputs) from Prior State unless completed or superseded in the new turns."
            f"{skill_clause}{chain_clause}{grounding_clause} Do not invent details.\n\n"
            f"{sections_guide}\n\n"
            f"{prior_heading}\n{prior_block}\n\n"
            f"### Extracted Signals (New Turns)\n{write_ledger}\n\n{det_summary}\n\n"
            f"### Conversation Excerpts (New Turns)\n{transcript}"
        )

    return (
        "Summarize this coding conversation segment into a comprehensive, factual state handoff "
        f"(strictly under {budget} characters). Do not over-compress into generic summaries; retain concrete "
        f"technical facts.{skill_clause}{grounding_clause} Do not invent details.\n\n"
        f"{sections_guide}\n\n"
        f"### Extracted Signals\n{write_ledger}\n\n{det_summary}\n\n"
        f"### Conversation Excerpts\n{transcript}"
    )


def build_llm_compaction_pair(
    summary_text: str,
    raw_segment: list[Any],
    *,
    budget: int = DEFAULT_COMPACT_SUMMARY_BUDGET,
    single_user_message: bool = False,
    chain_depth: int = 1,
    segment: list[Any] | None = None,
    prior_summary: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Wrap an LLM-generated summary into the standard Auto-Compact V2 (user, model) pair.

    Enforces a deterministic grounding gate: every commit hash, metric number, and file
    path in the LLM summary must exist in ``segment`` / ``prior_summary``. If grounding
    fails, the LLM summary is rejected and replaced with the deterministic structured
    compaction output. Protected structured memory (ideas, decisions, constraints) is
    always preserved regardless of ``budget``.
    """
    from .epoch_memory import (
        extract_memory_from_contents,
        extract_structured_memory,
        has_injected_epoch_memory,
        has_meaningful_memory,
        merge_epoch_memory,
        render_epoch_memory_block,
        verify_summary_grounding,
    )

    budget = max(512, int(budget))
    breakdown = measure_contents_breakdown(raw_segment)
    header = (
        f"[FROSTBYTE_AUTO_COMPACT format={COMPACT_FORMAT_VERSION} mode=llm chain_depth={max(1, int(chain_depth))} "
        f"compacted_messages={len(raw_segment)} raw_chars={breakdown['total_chars']} "
        f"thought_sig_chars={breakdown['thought_signature_chars']}]\n"
    )
    body, downgraded_tags = _sanitize_llm_compaction_summary_with_stats(
        summary_text,
        segment=segment,
        prior_summary=prior_summary,
    )

    # Gate verifikasi: reject LLM summary if it fabricates hashes, numbers, or paths.
    gate_rejected = 0
    ungrounded_report: dict[str, list[str]] = {}
    if segment is not None:
        source_chunks: list[str] = []
        if prior_summary:
            source_chunks.append(prior_summary)
        for msg in segment:
            if not isinstance(msg, dict):
                continue
            for part in msg.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str):
                    source_chunks.append(part["text"])
                fc = part.get("functionCall")
                if isinstance(fc, dict):
                    source_chunks.append(_dumps(fc))
                fr = part.get("functionResponse")
                if isinstance(fr, dict):
                    source_chunks.append(_dumps(fr))
        source_text = "\n".join(source_chunks)
        grounded_ok, ungrounded_report = verify_summary_grounding(body, source_text)
        if not grounded_ok:
            gate_rejected = 1
            det_pair, det_stats = build_compaction_pair(
                segment,
                budget=budget,
                single_user_message=single_user_message,
                prior_summary=prior_summary,
                raw_segment=raw_segment,
                chain_depth=chain_depth,
            )
            det_stats["downgraded_implemented_tags"] = downgraded_tags
            det_stats["verification_gate_rejected"] = 1
            det_stats["ungrounded_count"] = sum(len(v) for v in ungrounded_report.values())
            return det_pair, det_stats

    # Always preserve structured epoch memory (ideas, decisions, constraints) verbatim
    epoch_mem = extract_memory_from_contents(segment or [])
    if prior_summary:
        epoch_mem = merge_epoch_memory(extract_structured_memory(prior_summary, source="prior_epoch"), epoch_mem)
    mem_block = (
        render_epoch_memory_block(epoch_mem, revision=max(1, int(chain_depth)), max_chars=max(1200, int(budget * 0.50)))
        if has_meaningful_memory(epoch_mem) and not has_injected_epoch_memory(body)
        else ""
    )
    max_body = max(128, budget - len(header) - (len(mem_block) + 2 if mem_block else 0))
    if len(body) > max_body:
        body = body[: max(0, max_body - 1)] + "…"
    full_text = header + (f"{mem_block}\n\n{body}" if mem_block else body)
    pair = (
        [{"role": "user", "parts": [{"text": full_text}]}]
        if single_user_message
        else [
            {"role": "user", "parts": [{"text": full_text}]},
            {"role": "model", "parts": [{"text": _COMPACT_ACK_TEXT}]},
        ]
    )
    out_chars = sum(len(_dumps(m)) for m in pair)
    return pair, {
        "raw_chars": breakdown["total_chars"],
        "out_chars": out_chars,
        "thought_signature_chars": breakdown["thought_signature_chars"],
        "thought_signature_count": breakdown["thought_signature_count"],
        "downgraded_implemented_tags": downgraded_tags,
        "verification_gate_rejected": gate_rejected,
        "ungrounded_count": sum(len(v) for v in ungrounded_report.values()),
    }


def _find_safe_parts_compact_cutoff(parts: list[Any], tail_parts: int) -> int:
    """Find the largest part index <= len(parts) - tail_parts with balanced calls and no orphaned response."""
    n = len(parts)
    max_cut = n - max(1, int(tail_parts))
    if max_cut < 2:
        return 0
    open_ids: set[str] = set()
    open_anon = 0
    balanced_at = [False] * (n + 1)
    balanced_at[0] = True
    for idx, part in enumerate(parts):
        if isinstance(part, dict):
            fc = part.get("functionCall")
            if isinstance(fc, dict):
                fc_id = fc.get("id")
                if isinstance(fc_id, str) and fc_id:
                    open_ids.add(fc_id)
                else:
                    open_anon += 1
            fr = part.get("functionResponse")
            if isinstance(fr, dict):
                fr_id = fr.get("id")
                if isinstance(fr_id, str) and fr_id and fr_id in open_ids:
                    open_ids.discard(fr_id)
                elif open_anon > 0:
                    open_anon -= 1
                elif open_ids:
                    open_ids.pop()
        balanced_at[idx + 1] = not open_ids and open_anon == 0

    for cut in range(max_cut, 1, -1):
        if not balanced_at[cut]:
            continue
        nxt = parts[cut] if cut < n else None
        if isinstance(nxt, dict) and "functionResponse" in nxt:
            continue
        return cut
    return 0


