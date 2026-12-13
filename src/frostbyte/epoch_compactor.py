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


def _format_write_anchor(tool_name: str, path: str, args: dict[str, Any]) -> str:
    raw = ""
    for key in ("Content", "content", "Replacement", "replacement", "CodeContent", "TargetContent"):
        val = args.get(key)
        if isinstance(val, str) and val:
            raw = val
            break
    if not raw:
        return f"- `{path}` ({tool_name})"
    lines = raw.splitlines()
    raw_bytes = len(raw.encode("utf-8"))
    sha8 = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    head = next((ln.strip() for ln in lines if ln.strip()), "")[:80]
    tail = next((ln.strip() for ln in reversed(lines) if ln.strip()), "")[:80]
    preview = head if (not tail or tail == head) else f"{head} ... {tail}"
    return f"- `{path}` ({tool_name}, {len(lines)}L/{raw_bytes}B sha256:{sha8}) | `{preview}`"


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
    pending_cmds: dict[str, str] = {}
    pending_cmd_queue: list[str] = []
    pending_tools: dict[str, str] = {}
    pending_tool_queue: list[str] = []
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
                        writes.pop(path, None)
                        writes[path] = _format_write_anchor(name, path, args)
                    label = _format_call_preview(name, args)
                elif eff_name in _READ_TOOL_NAMES:
                    path = _extract_path_from_args(eff_args)
                    if path and path not in reads_seen:
                        reads_seen.add(path)
                        reads.append(path)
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
                else:
                    if isinstance(call_id, str) and call_id in pending_tools:
                        tool_label = pending_tools.pop(call_id)
                    elif pending_tool_queue:
                        tool_label = pending_tool_queue.pop(0)
                    else:
                        tool_label = name
                    resp_text = _extract_response_text(fr.get("response"), budget=260)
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
        "reads": reads,
        "commands": commands,
        "tool_outcomes": tool_outcomes,
        "assistant_conclusions": assistant_conclusions,
    }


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
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Deterministically compact completed history into a clean (user, model) pair within budget."""
    budget = max(512, int(budget))
    stats_segment = raw_segment if raw_segment is not None else segment
    breakdown = measure_contents_breakdown(stats_segment)
    signals = _extract_compact_signals(segment)

    header = (
        f"[FROSTBYTE_AUTO_COMPACT format={COMPACT_FORMAT_VERSION} "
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
    reads_filtered = [
        p for p in signals["reads"]
        if not (prune_idle_skills and extract_skill_name_from_path(p))
    ]
    if reads_filtered:
        write_items = [*write_items, "- Read files: " + ", ".join(f"`{p}`" for p in reads_filtered[-20:])]

    cmd_items = [f"- `{cmd}` -> {out}" for cmd, out in reversed(signals["commands"][-15:])]
    tool_items = [f"- `{tool}` -> {out}" for tool, out in reversed(signals["tool_outcomes"][-15:])]
    conc_items = [f"- {c}" for c in reversed(signals["assistant_conclusions"][-6:])]

    rem = max(0, budget - len(header))
    sections_spec: list[tuple[str, list[str], int]] = []
    prior_clean = (prior_summary or "").strip()
    if prior_clean:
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
    remaining_total = rem
    for title, items, share in sections_spec:
        if remaining_total <= 32:
            break
        sec = _pack_section(title, items, min(share, remaining_total - 2))
        if sec:
            parts_out.append(sec)
            remaining_total -= len(sec) + 2

    summary_text = "\n\n".join(parts_out)
    if len(summary_text) > budget:
        summary_text = summary_text[: max(0, budget - 1)] + "…"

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
) -> str:
    """Build a compact prompt for a small LLM to summarize ``segment`` into a structured handoff."""
    budget = max(512, int(budget))
    det_pair, _ = build_compaction_pair(
        segment,
        budget=min(budget, 6_000),
        prior_summary=None,
        raw_segment=raw_segment,
        prune_idle_skills=prune_idle_skills,
    )
    det_summary = det_pair[0]["parts"][0]["text"]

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
        "- **Architectural & Design Decisions**: chosen approach, rationale (why), and rejected alternatives.\n"
        "- **Exact Files & Symbols Modified / Verified**: full paths, function/class/constant names, and concrete before -> after behavior.\n"
        "- **Command, Test & Tool Outcomes**: exact commands run, exit codes, pass/fail counts, and live verification vs unverified items.\n"
        "- **Open Tasks & Next Steps**: pending work, blockers, or exact next commands."
    )
    prior_clean = (prior_summary or "").strip()
    if prior_clean:
        return (
            "Update the Prior State Handoff with the new turns below into a comprehensive, factual state handoff "
            f"(strictly under {budget} characters). Preserve concrete details (paths, symbols, root causes, metrics, "
            "decisions, and verified command outputs) from Prior State unless completed or superseded in the new turns."
            f"{skill_clause} Do not invent details.\n\n"
            f"{sections_guide}\n\n"
            f"### Prior State Handoff\n{prior_clean}\n\n"
            f"### Extracted Signals (New Turns)\n{det_summary}\n\n"
            f"### Conversation Excerpts (New Turns)\n{transcript}"
        )

    return (
        "Summarize this coding conversation segment into a comprehensive, factual state handoff "
        f"(strictly under {budget} characters). Do not over-compress into generic summaries; retain concrete "
        f"technical facts.{skill_clause} Do not invent details.\n\n"
        f"{sections_guide}\n\n"
        f"### Extracted Signals\n{det_summary}\n\n"
        f"### Conversation Excerpts\n{transcript}"
    )


def build_llm_compaction_pair(
    summary_text: str,
    raw_segment: list[Any],
    *,
    budget: int = DEFAULT_COMPACT_SUMMARY_BUDGET,
    single_user_message: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Wrap an LLM-generated summary into the standard Auto-Compact V2 (user, model) pair."""
    budget = max(512, int(budget))
    breakdown = measure_contents_breakdown(raw_segment)
    header = (
        f"[FROSTBYTE_AUTO_COMPACT format={COMPACT_FORMAT_VERSION} mode=llm "
        f"compacted_messages={len(raw_segment)} raw_chars={breakdown['total_chars']} "
        f"thought_sig_chars={breakdown['thought_signature_chars']}]\n"
    )
    body = (summary_text or "").strip()
    max_body = max(128, budget - len(header))
    if len(body) > max_body:
        body = body[: max(0, max_body - 1)] + "…"
    pair = (
        [{"role": "user", "parts": [{"text": header + body}]}]
        if single_user_message
        else [
            {"role": "user", "parts": [{"text": header + body}]},
            {"role": "model", "parts": [{"text": _COMPACT_ACK_TEXT}]},
        ]
    )
    out_chars = sum(len(_dumps(m)) for m in pair)
    return pair, {
        "raw_chars": breakdown["total_chars"],
        "out_chars": out_chars,
        "thought_signature_chars": breakdown["thought_signature_chars"],
        "thought_signature_count": breakdown["thought_signature_count"],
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


