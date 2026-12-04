"""Deterministic prefix summarizer for the MITM context proxy.

Rewrites the *old* part of a Gemini `contents` history and keeps the rewrite
byte-stable across turns so the provider prompt cache keeps hitting.

Cache-stability design (the important part):

- Hashes are computed over *prefixes* of fixed lengths (chain hash), so when
  the conversation grows, the hash of messages ``0..k`` never changes.
- A stored rewrite for prefix length ``k`` is served verbatim forever; new
  messages beyond ``k`` are appended untouched. The request prefix is stable
  -> cache hits continue.
- The rewrite boundary is only *extended* when at least ``extend_min`` new
  messages have accumulated (one deliberate cache miss per extension).

Protocol safety rules:

- ``functionCall`` parts pass through VERBATIM (thought signatures live there).
- parts flagged ``thought``/``thoughtSignature`` pass through verbatim.
- ``functionResponse`` parts keep ``name``; only the payload is condensed,
  so tool_call / tool_result pairing survives.
- plain ``text`` parts above a size threshold are condensed.
"""

from __future__ import annotations

from collections import Counter, OrderedDict
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Callable

from frostbyte.condenser import condense

DEFAULT_TAIL_KEEP = 8
DEFAULT_MIN_MESSAGES = 14
DEFAULT_MIN_CHARS = 14_000
DEFAULT_TAIL_PARTS = 2
DEFAULT_EXTEND_MIN = 20
DEFAULT_EXTEND_MIN_CHARS = 56_000  # minimum rewritable delta chars (~14k tokens) before invalidating frozen prefix cache
DEFAULT_EXTEND_FORCE_CHARS = 140_000  # force boundary extension when rewritable delta chars grow past ~35k tokens
DEFAULT_TAIL_EAGER_MIN_CHARS = 0  # disabled by default: rewriting sent tail msgs busts Gemini prefix cache (~10x net loss)
DEFAULT_MIN_REWRITE_SAVINGS_CHARS = 16_000  # minimum actual chars removed (~4k tok) to justify a non-compact cache bust
DEFAULT_TEXT_THRESHOLD = 400  # chars; shorter text turns pass through
DEFAULT_RESPONSE_BUDGET = 250  # max chars for a condensed functionResponse payload
DEFAULT_READ_RESPONSE_BUDGET = 600  # preserve more context for file-read tools to avoid re-reads
DEFAULT_CALL_ARG_BUDGET = 200  # max chars per string arg inside unsigned functionCall.args
DEFAULT_CALL_CONTENT_BUDGET = 300  # larger budget for file Content/Target/Replacement anchors
DEFAULT_CALL_ARG_TIER = "content"  # rollout tier: off | safe | content | all
DEFAULT_MODEL_CONDENSE_MIN_CHARS = 2_500
DEFAULT_MODEL_CONDENSE_BUDGET = 900
MODEL_CONDENSE_MARKER = "[frostbyte condensed prior reply"
COMPACT_FORMAT_VERSION = "v2.1"
DEFAULT_COMPACT_MIN_MESSAGES = 48
DEFAULT_COMPACT_MIN_CHARS = 240_000
DEFAULT_COMPACT_SUMMARY_BUDGET = 8_000
DEFAULT_COMPACT_KEEP_RECENT_TURNS = 6
_COMPACT_ACK_TEXT = "Understood. Continuing from the compacted conversation state above."
_READ_TOOL_NAMES = frozenset({"read_file", "view_file", "sqz_read_file", "get_code_snippet"})
_EAGER_RESPONSE_TOOL_NAMES = frozenset({"run_command", "exec_command", "shell_command"})
_CURATED_CHECK_TOOL_NAMES = _EAGER_RESPONSE_TOOL_NAMES | frozenset({"call_mcp_tool"})
_PRESEND_CONDENSE_MCP_TOOLS = frozenset({
    "ctx_execute",
    "ctx_batch",
    "ctx_search",
    "sqz_grep",
    "sqz_list_dir",
    "sqz_recall",
    "search_graph",
    "query_graph",
    "trace_path",
    "get_file_outline",
    "get_architecture",
    "search_web",
})
_PRESEND_CONDENSE_TOOL_NAMES = _EAGER_RESPONSE_TOOL_NAMES | frozenset(
    {"command_status", "read_url_content", "grep_search", "find_by_name", "list_dir", "call_mcp_tool"}
)
_CURATED_FROSTBYTE_CMD_RE = re.compile(
    r"""^\s*(?:&\s*)?(?:["']?(?:[^"'\s]*[/\\])?frostbyte(?:\.exe)?["']?|(?:["']?(?:[^"'\s]*[/\\])?(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?["']?(?:\s+-\d+(?:\.\d+)?)?\s+-m\s+frostbyte))\s+(?:read|map|refs|bypass)\b""",
    re.IGNORECASE,
)


def _is_curated_frostbyte_call(fc_name: str, args: dict[str, Any]) -> bool:
    if fc_name == "call_mcp_tool":
        tool_name = str(args.get("ToolName") or args.get("tool_name") or "").strip().lower()
        return tool_name not in _PRESEND_CONDENSE_MCP_TOOLS
    if fc_name not in _EAGER_RESPONSE_TOOL_NAMES:
        return False
    cmd = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "")
    return bool(cmd and _CURATED_FROSTBYTE_CMD_RE.match(cmd))
_WRITE_TOOL_NAMES = frozenset({"write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "write_to_file"})
_CALL_ARG_SAFE_KEYS = frozenset({"code", "plan", "commandline", "prompt", "brief", "script", "query", "message"})
_CALL_ARG_CONTENT_KEYS = frozenset({"content"})
_CALL_ARG_EDIT_KEYS = frozenset({"target", "replacement"})

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TEMPLATE_NORM_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
    r"|\b(?:0x)?[0-9a-fA-F]{8,}\b"
    r"|\b\d+(?:\.\d+)?\b"
)
_WS_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_./:-]{1,}")

_ERROR_SIGNAL_RE = re.compile(
    r"(?i)\b(?:error|fail(?:ed|ure)?|exception|traceback|assertionerror|panic|fatal|warn(?:ing)?|exit\s+code\s+[1-9]\d*|errno|denied|timeout|refused)\b"
)
_SUMMARY_SIGNAL_RE = re.compile(
    r"(?i)(?:\b(?:passed|failed|skipped|total|saved|summary|result|commit|diff --git)\b|^@@\s|^(?:def|class|async def)\s|[A-Za-z0-9_./\\-]+\.[a-z]{1,4}:\d+)"
)
_BOILERPLATE_RE = re.compile(r"^[\s\-=_*~#|.+]+$")

Condenser = Callable[[str, int], str]


def _normalize_template(line: str) -> str:
    s = _TEMPLATE_NORM_RE.sub("<N>", line.strip())
    return _WS_RE.sub(" ", s)


def _tokenize(line: str) -> set[str]:
    return {m.group(0).lower() for m in _WORD_RE.finditer(line)}


def select_key_lines(text: str, budget: int) -> str:
    """Deterministically select high-signal, non-redundant lines within `budget` chars.

    Pipeline (O(n*K), pure Python, deterministic):
    1. Strip ANSI codes and deduplicate lines sharing a normalized template.
    2. Score unique candidates by rare-term TF-IDF + error/summary/anchor signals.
    3. Select up to top-K=120 candidates, then greedily pack via MMR (lambda=0.7).
    4. Emit selected lines in original chronological order, strictly <= budget.
    """
    if budget <= 0:
        return ""
    cleaned = _ANSI_RE.sub("", text).strip()
    if len(cleaned) <= budget:
        return cleaned

    raw_lines = [ln.rstrip() for ln in cleaned.splitlines() if ln.strip()]
    if not raw_lines:
        return cleaned[:budget]

    # Single-line or ultra-long lines (e.g. prose paragraph): split into clauses before scoring
    if len(raw_lines) <= 2 and len(cleaned) > budget:
        split_lines = [s.strip() for s in re.split(r"(?<=[.!?])\s+|;\s+", cleaned) if s.strip()]
        if len(split_lines) > 2:
            raw_lines = split_lines

    # 1. Template normalization & dedup across entire text (handles non-adjacent "differ by 1 number" spam)
    # Cap scanned lines at 2500 for guaranteed <50ms latency even on huge dumps.
    if len(raw_lines) > 2500:
        raw_lines = raw_lines[:1500] + raw_lines[-1000:]

    tpl_first_idx: dict[str, int] = {}
    tpl_counts: Counter[str] = Counter()
    tpl_last: dict[str, tuple[int, str]] = {}
    for idx, ln in enumerate(raw_lines):
        tpl = _normalize_template(ln)
        tpl_counts[tpl] += 1
        if tpl not in tpl_first_idx:
            tpl_first_idx[tpl] = idx
        tpl_last[tpl] = (idx, ln)

    deduped: list[tuple[int, str]] = []
    seen_tpls: set[str] = set()
    for idx, ln in enumerate(raw_lines):
        tpl = _normalize_template(ln)
        if tpl in seen_tpls:
            continue
        seen_tpls.add(tpl)
        cnt = tpl_counts[tpl]
        if cnt > 1:
            annotated = f"{ln} [×{cnt}]"
            deduped.append((idx, annotated))
            last_idx, last_ln = tpl_last[tpl]
            if cnt >= 3 and last_idx != idx and _ERROR_SIGNAL_RE.search(last_ln):
                deduped.append((last_idx, last_ln))
        else:
            deduped.append((idx, ln))

    total_orig = len(raw_lines)
    # 2. Tokenize & compute DF/IDF across deduped candidates
    tokens_list: list[set[str]] = []
    df: Counter[str] = Counter()
    for _, ln in deduped:
        toks = _tokenize(ln)
        tokens_list.append(toks)
        for tok in toks:
            df[tok] += 1

    n_docs = max(1, len(deduped))
    scored: list[tuple[float, int, str, set[str]]] = []
    for pos, (orig_idx, ln) in enumerate(deduped):
        toks = tokens_list[pos]
        if _BOILERPLATE_RE.match(ln):
            base = -3.0
        else:
            idf_sum = sum(math.log((n_docs + 1.0) / (df[t] + 0.5)) for t in toks)
            tf_score = idf_sum / max(1.0, math.sqrt(len(toks) or 1))
            sig = 0.0
            if _ERROR_SIGNAL_RE.search(ln):
                sig += 3.2
            if _SUMMARY_SIGNAL_RE.search(ln):
                sig += 1.6
            if orig_idx == 0:
                sig += 1.5
            elif orig_idx >= total_orig - 2:
                sig += 1.4
            if len(ln) < 8:
                sig -= 1.2
            base = tf_score + sig
        scored.append((base, orig_idx, ln, toks))

    # 3. Take Top-K=48 candidates (deterministic tie-break by orig_idx) and apply MMR (lambda=0.7)
    scored.sort(key=lambda x: (-x[0], x[1]))
    pool = scored[:48]
    max_s = max((x[0] for x in pool), default=1.0)
    min_s = min((x[0] for x in pool), default=0.0)
    span = max(1e-6, max_s - min_s)

    selected: list[tuple[int, str]] = []
    selected_toks: list[set[str]] = []
    remaining = list(range(len(pool)))
    cur_chars = 0
    lam = 0.7

    while remaining and budget - cur_chars >= 12:
        best_mmr = -1e9
        best_pos = -1
        best_item: tuple[int, float, int, str, set[str]] | None = None
        next_remaining: list[int] = []
        for p_idx in remaining:
            base, orig_idx, ln, toks = pool[p_idx]
            needed = len(ln) + (1 if selected else 0)
            if cur_chars + needed > budget:
                continue
            next_remaining.append(p_idx)
            norm_s = (base - min_s) / span
            max_sim = 0.0
            if toks and selected_toks:
                for st in selected_toks:
                    if not st:
                        continue
                    inter = len(toks & st)
                    if inter:
                        sim = inter / (len(toks) + len(st) - inter)
                        if sim > max_sim:
                            max_sim = sim
            mmr = lam * norm_s - (1.0 - lam) * max_sim
            if mmr > best_mmr + 1e-12 or (abs(mmr - best_mmr) <= 1e-12 and (best_item is None or orig_idx < best_item[2])):
                best_mmr = mmr
                best_pos = len(next_remaining) - 1
                best_item = (p_idx, base, orig_idx, ln, toks)

        if best_item is None:
            break
        next_remaining.pop(best_pos)
        remaining = next_remaining
        _, _, orig_idx, ln, toks = best_item
        selected.append((orig_idx, ln))
        selected_toks.append(toks)
        cur_chars += len(ln) + (1 if len(selected) > 1 else 0)

    if not selected:
        # Budget is smaller than every single line: emit truncated highest-ranked line
        top_ln = pool[0][2]
        return top_ln[: max(0, budget - 1)] + ("…" if budget >= 1 else "")

    selected.sort(key=lambda x: x[0])
    out = "\n".join(ln for _, ln in selected)
    omitted = len(raw_lines) - len(selected)
    if omitted > 0:
        note = f"\n[+{omitted} lines omitted]"
        if len(out) + len(note) <= budget:
            out += note
    return out[:budget]


def _default_condense(text: str, max_bytes: int) -> str:
    """Condense via structural JSON condenser for compact JSON, or V1 select_key_lines."""
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")) and text.count("\n") <= 3:
        result = condense(text, max_bytes=max_bytes)
        lines = result.text.splitlines()
        if lines and lines[0].startswith("[frostbyte:"):
            lines = lines[1:]
        out = "\n".join(lines).strip()
        if len(out) <= max_bytes:
            return out
    return select_key_lines(text, max_bytes)


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _is_immutable_part(part: Any, *, drop_old_thoughts: bool = False) -> bool:
    """Return True if _summarize_part passes this part through verbatim."""
    if not isinstance(part, dict):
        return False
    if part.get("thoughtSignature"):
        if not drop_old_thoughts or "functionCall" in part or "functionResponse" in part:
            return True
    if part.get("inlineData") is not None or part.get("fileData") is not None:
        return True
    if part.get("thought") and not drop_old_thoughts:
        return True
    fc = part.get("functionCall")
    if isinstance(fc, dict) and "thoughtSignature" in fc:
        return True
    return False


def _rewritable_chars(messages: list[Any], *, drop_old_thoughts: bool = False) -> int:
    """Character count of messages excluding immutable parts (e.g. thoughtSignature)."""
    total = 0
    for msg in messages:
        raw = len(_dumps(msg))
        if isinstance(msg, dict):
            parts = msg.get("parts")
            if isinstance(parts, list):
                imm = sum(
                    len(_dumps(p))
                    for p in parts
                    if _is_immutable_part(p, drop_old_thoughts=drop_old_thoughts)
                )
                raw = max(0, raw - imm)
        total += raw
    return total


def prefix_hashes(messages: list[Any], *, seed: bytes = b"") -> list[str]:
    """Chain hashes: element i = sha256 of serialized messages[0..i]. O(n)."""
    hashes: list[str] = []
    h = hashlib.sha256()
    if seed:
        h.update(seed)
    for msg in messages:
        h.update(_dumps(msg).encode("utf-8"))
        h.update(b"\x00")
        hashes.append(h.hexdigest())
    return hashes


def _extract_response_text(resp: Any, *, budget: int) -> str:
    """Unwrap primary text payload from functionResponse dicts so line-level summarization runs."""
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        if len(resp) == 1:
            val = next(iter(resp.values()))
            if isinstance(val, str):
                return val
        elif len(resp) > 1:
            raw_json = _dumps(resp)
            for key in ("output", "content", "result", "stdout", "text", "error"):
                val = resp.get(key)
                if isinstance(val, str) and (len(val) > budget or len(val) >= int(len(raw_json) * 0.7)):
                    meta_items: list[str] = []
                    for mk, mv in resp.items():
                        if mk == key:
                            continue
                        if isinstance(mv, (str, int, float, bool)):
                            sv = str(mv)
                            if sv and len(sv) <= 120:
                                meta_items.append(f"{mk}={sv}")
                    if meta_items:
                        return f"[meta: {', '.join(meta_items)}]\n{val}"
                    return val
            return raw_json
    return _dumps(resp)


def _basename_hint(path_val: str) -> str:
    parts = [p for p in path_val.replace("\\", "/").split("/") if p]
    return parts[-1] if parts else ""


def _make_semantic_arg_stub(
    value: str,
    *,
    budget: int,
    condense_fn: Condenser,
    path_hint: str = "",
) -> str:
    """Build a deterministic stub with semantic anchor (path, lines, bytes, sha256) + key preview."""
    lines = value.splitlines()
    raw_bytes = len(value.encode("utf-8"))
    sha8 = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    path_part = f" path={path_hint}" if path_hint else ""
    header = f"[frostbyte: condensed{path_part} {len(lines)}L/{raw_bytes}B sha256:{sha8}]"
    body_budget = max(80, budget - len(header) - 1)
    body = condense_fn(value, body_budget)
    if not body:
        body = value[: body_budget - 1] + "…"
    if len(lines) >= 3:
        first_line = next((ln.strip() for ln in lines if ln.strip()), "")
        if first_line and first_line not in body and len(first_line) + 20 < body_budget:
            trimmed = condense_fn(value, max(40, body_budget - len(first_line) - 1))
            if trimmed and len(first_line) + 1 + len(trimmed) <= body_budget:
                body = f"{first_line}\n{trimmed}"
    return f"{header}\n{body}"


def _condense_call_args(
    obj: Any,
    *,
    budget: int,
    condense_fn: Condenser,
    tier: str = DEFAULT_CALL_ARG_TIER,
    path_hint: str = "",
    depth: int = 0,
) -> tuple[Any, bool]:
    """Deterministically condense oversized string args in unsigned functionCall dicts per rollout tier."""
    norm_tier = (tier or "off").strip().lower()
    if norm_tier == "off" or depth > 2 or not isinstance(obj, dict) or "thoughtSignature" in obj:
        return obj, False
    cur_path = path_hint
    if not cur_path:
        for pk in ("Path", "path", "TargetFile", "AbsolutePath", "file"):
            pv = obj.get(pk)
            if isinstance(pv, str) and pv.strip() and len(pv) <= 400:
                cur_path = _basename_hint(pv.strip())
                break
    out: dict[str, Any] = {}
    changed = False
    for k, v in obj.items():
        kl = k.lower()
        eff_budget = 0
        if kl in _CALL_ARG_SAFE_KEYS:
            eff_budget = budget
        elif norm_tier in {"content", "all"} and kl in _CALL_ARG_CONTENT_KEYS:
            eff_budget = max(budget, DEFAULT_CALL_CONTENT_BUDGET)
        elif norm_tier == "all" and kl in _CALL_ARG_EDIT_KEYS:
            eff_budget = max(budget, DEFAULT_CALL_CONTENT_BUDGET)

        if eff_budget > 0 and isinstance(v, str) and len(v) > eff_budget:
            stub = _make_semantic_arg_stub(
                v,
                budget=eff_budget,
                condense_fn=condense_fn,
                path_hint=cur_path if kl in (_CALL_ARG_CONTENT_KEYS | _CALL_ARG_EDIT_KEYS) else "",
            )
            if len(stub) < len(v):
                out[k] = stub
                changed = True
                continue
        elif isinstance(v, dict):
            sub, sub_changed = _condense_call_args(
                v,
                budget=budget,
                condense_fn=condense_fn,
                tier=norm_tier,
                path_hint=cur_path,
                depth=depth + 1,
            )
            if sub_changed:
                out[k] = sub
                changed = True
                continue
        out[k] = v
    return (out, True) if changed else (obj, False)


def _has_thought_signature(part: dict[str, Any]) -> bool:
    if part.get("thoughtSignature") or part.get("thought_signature"):
        return True
    fc = part.get("functionCall")
    if isinstance(fc, dict) and (fc.get("thoughtSignature") or fc.get("thought_signature")):
        return True
    return False


def _is_droppable_unsigned_thought(part: dict[str, Any]) -> bool:
    if part.get("thought") is not True:
        return False
    if _has_thought_signature(part):
        return False
    if (
        "functionCall" in part
        or "functionResponse" in part
        or part.get("inlineData") is not None
        or part.get("fileData") is not None
    ):
        return False
    return True


def _summarize_part(
    part: dict[str, Any],
    *,
    text_threshold: int,
    response_budget: int,
    condense_fn: Condenser,
    call_arg_budget: int = DEFAULT_CALL_ARG_BUDGET,
    call_arg_tier: str = DEFAULT_CALL_ARG_TIER,
) -> dict[str, Any]:
    if part.get("thought") or part.get("thoughtSignature"):
        return part
    if part.get("inlineData") is not None or part.get("fileData") is not None:
        return part

    if part.get("functionCall") is not None:
        if call_arg_budget <= 0 or (call_arg_tier or "off").strip().lower() == "off":
            return part
        fc = part["functionCall"]
        if not isinstance(fc, dict) or "thoughtSignature" in fc:
            return part
        args = fc.get("args")
        if not isinstance(args, dict):
            return part
        new_args, changed = _condense_call_args(
            args,
            budget=call_arg_budget,
            condense_fn=condense_fn,
            tier=call_arg_tier,
        )
        if not changed:
            return part
        return {**part, "functionCall": {**fc, "args": new_args}}

    if part.get("functionResponse") is not None:
        fr = dict(part["functionResponse"])
        name = str(fr.get("name", ""))
        resp = fr.get("response")
        raw_rendered = resp if isinstance(resp, str) else _dumps(resp)
        budget = max(response_budget, DEFAULT_READ_RESPONSE_BUDGET) if name in _READ_TOOL_NAMES else response_budget
        rendered = _extract_response_text(resp, budget=budget)
        if len(rendered) <= budget:
            return part
        condensed = condense_fn(rendered, budget)
        if not condensed:
            condensed = rendered[: budget - 1] + "…"
        if len(condensed) >= len(raw_rendered):
            return part
        fr["response"] = {
            "frostbyte_mitm_summary": True,
            "original_bytes": len(raw_rendered.encode("utf-8")),
            "output": condensed,
        }
        return {"functionResponse": fr}

    text = part.get("text")
    if isinstance(text, str) and len(text) > text_threshold:
        condensed = condense_fn(text, text_threshold)
        if condensed and len(condensed) < int(len(text) * 0.85):
            return {"text": condensed}
    return part


_DEDUP_MIN_CHARS = 120
_FILE_BLOCK_MIN_CHARS = 200
_FILE_BLOCK_RE = re.compile(
    r"(?m)^(?P<label>File|Path):\s*(?P<path>[^\r\n]+)\r?\n```[^\r\n]*\r?\n(?P<body>[\s\S]*?)\r?\n```"
)
_SHOWING_LINES_RE = re.compile(r"Showing lines\s+(\d+)-(\d+)")


def _norm_dedup_path(raw_path: str) -> str:
    p = raw_path.strip().strip("`'\"").replace("\\", "/")
    while "//" in p and not p.startswith("//"):
        p = p.replace("//", "/")
    if p.startswith("./"):
        p = p[2:]
    if len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        p = p.lower()
    return p


def _extract_read_range_from_args(args: dict[str, Any]) -> str:
    if "offset" in args or "limit" in args:
        return f"sqz:{args.get('offset')}:{args.get('limit')}"
    start = args.get("StartLine") if args.get("StartLine") is not None else args.get("start_line")
    end = args.get("EndLine") if args.get("EndLine") is not None else args.get("end_line")
    s_str = str(start) if isinstance(start, int) and not isinstance(start, bool) else ""
    e_str = str(end) if isinstance(end, int) and not isinstance(end, bool) else ""
    return f"{s_str}:{e_str}"


def _extract_read_meta_from_response(resp: Any) -> tuple[str, str]:
    raw_path = ""
    rng = ""
    if isinstance(resp, dict):
        raw_path = _extract_path_from_args(resp)
        for key in ("output", "content", "result", "text"):
            val = resp.get(key)
            if isinstance(val, str):
                m = _SHOWING_LINES_RE.search(val[:200])
                if m:
                    rng = f"{m.group(1)}:{m.group(2)}"
                break
    elif isinstance(resp, str):
        m = _SHOWING_LINES_RE.search(resp[:200])
        if m:
            rng = f"{m.group(1)}:{m.group(2)}"
    return raw_path, rng


def _plan_dedup_targets(
    messages: list[Any],
    *,
    msg_offset: int = 0,
    label_unit: str = "msg",
) -> tuple[dict[tuple[int, int], tuple[str, str, int]], dict[tuple[int, int, int, int], tuple[str, str]]]:
    """Identify superseded read responses and duplicate file blocks in a segment.

    Returns:
      - resp_targets: (msg_idx, part_idx) -> (path_label, ref_label, raw_bytes)
      - text_block_targets: (msg_idx, part_idx, start_char, end_char) -> (path_label, ref_label)
    """
    pending_by_id: dict[str, tuple[str, str, str, str]] = {}
    pending_by_name: dict[str, list[tuple[str, str, str]]] = {}
    events: list[dict[str, Any]] = []

    for m_idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        for p_idx, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            if part.get("thought") or part.get("thoughtSignature"):
                continue

            fc = part.get("functionCall")
            if isinstance(fc, dict):
                fc_name = str(fc.get("name", ""))
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                eff_name, eff_args = _resolve_mcp_tool(fc_name, args)
                raw_path = _extract_path_from_args(eff_args)
                norm_path = _norm_dedup_path(raw_path) if raw_path else ""
                if eff_name in _READ_TOOL_NAMES:
                    rng = _extract_read_range_from_args(eff_args)
                    fc_id = fc.get("id")
                    meta = (eff_name, norm_path, raw_path, rng)
                    if isinstance(fc_id, str) and fc_id:
                        pending_by_id[fc_id] = meta
                    pending_by_name.setdefault(fc_name, []).append((norm_path, raw_path, rng))
                elif fc_name == "call_mcp_tool":
                    pending_by_name.setdefault(fc_name, []).append(None)
                elif eff_name in _WRITE_TOOL_NAMES and norm_path:
                    events.append(
                        {
                            "kind": "write",
                            "m_idx": m_idx,
                            "p_idx": p_idx,
                            "norm_path": norm_path,
                            "raw_path": raw_path,
                        }
                    )
                continue

            fr = part.get("functionResponse")
            if isinstance(fr, dict):
                fr_name = str(fr.get("name", ""))
                fr_id = fr.get("id")
                is_mcp_read = fr_name == "call_mcp_tool" and (
                    (isinstance(fr_id, str) and fr_id in pending_by_id)
                    or bool(pending_by_name.get("call_mcp_tool"))
                )
                if fr_name not in _READ_TOOL_NAMES and not is_mcp_read:
                    continue
                norm_path = ""
                raw_path = ""
                rng = ":"
                if isinstance(fr_id, str) and fr_id and fr_id in pending_by_id:
                    _, norm_path, raw_path, rng = pending_by_id.pop(fr_id)
                elif pending_by_name.get(fr_name):
                    item = pending_by_name[fr_name].pop(0)
                    if item is None:
                        continue
                    norm_path, raw_path, rng = item
                elif fr_name == "call_mcp_tool":
                    continue
                resp = fr.get("response")
                fb_path, fb_rng = _extract_read_meta_from_response(resp)
                if not raw_path and fb_path:
                    raw_path = fb_path
                    norm_path = _norm_dedup_path(raw_path)
                if rng == ":" and fb_rng:
                    rng = fb_rng
                raw_rendered = resp if isinstance(resp, str) else _dumps(resp)
                sha16 = hashlib.sha256(raw_rendered.encode("utf-8")).hexdigest()[:16]
                events.append(
                    {
                        "kind": "read",
                        "m_idx": m_idx,
                        "p_idx": p_idx,
                        "norm_path": norm_path,
                        "raw_path": raw_path or fr_name,
                        "rng": rng or ":",
                        "sha": sha16,
                        "raw_len": len(raw_rendered),
                        "raw_bytes": len(raw_rendered.encode("utf-8")),
                    }
                )
                continue

            text = part.get("text")
            if isinstance(text, str) and len(text) >= _FILE_BLOCK_MIN_CHARS:
                for match in _FILE_BLOCK_RE.finditer(text):
                    block = match.group(0)
                    if len(block) < _FILE_BLOCK_MIN_CHARS:
                        continue
                    raw_path = match.group("path").strip()
                    norm_path = _norm_dedup_path(raw_path)
                    body_norm = match.group("body").strip()
                    sha16 = hashlib.sha256(f"{norm_path}\0{body_norm}".encode("utf-8")).hexdigest()[:16]
                    events.append(
                        {
                            "kind": "text_block",
                            "m_idx": m_idx,
                            "p_idx": p_idx,
                            "span": (match.start(), match.end()),
                            "norm_path": norm_path,
                            "raw_path": raw_path,
                            "sha": sha16,
                        }
                    )

    resp_targets: dict[tuple[int, int], tuple[str, str, int]] = {}
    text_block_targets: dict[tuple[int, int, int, int], tuple[str, str]] = {}

    latest_write_by_path: dict[str, int] = {}
    latest_full_read_by_path: dict[str, int] = {}
    latest_read_by_path_rng: dict[tuple[str, str], int] = {}
    latest_read_by_sha: dict[str, int] = {}
    latest_block_by_sha: dict[str, int] = {}

    def _ref(ev: dict[str, Any]) -> int:
        if label_unit == "part":
            return ev["p_idx"] + 1
        return msg_offset + ev["m_idx"] + 1

    for ev in reversed(events):
        kind = ev["kind"]
        ref_num = _ref(ev)
        norm_path = ev["norm_path"]

        if kind == "write":
            latest_write_by_path.setdefault(norm_path, ref_num)
            continue

        if kind == "read":
            later_ref: int | None = None
            if norm_path:
                for cand in (
                    latest_write_by_path.get(norm_path),
                    latest_full_read_by_path.get(norm_path),
                    latest_read_by_path_rng.get((norm_path, ev["rng"])),
                    latest_read_by_sha.get(ev["sha"]),
                ):
                    if cand is not None:
                        later_ref = cand
                        break
            else:
                later_ref = latest_read_by_sha.get(ev["sha"])

            if later_ref is not None and ev["raw_len"] > _DEDUP_MIN_CHARS:
                label = _basename_hint(ev["raw_path"]) or ev["raw_path"]
                resp_targets[(ev["m_idx"], ev["p_idx"])] = (
                    label,
                    f"{label_unit} #{later_ref}",
                    ev["raw_bytes"],
                )

            if norm_path:
                latest_read_by_path_rng.setdefault((norm_path, ev["rng"]), ref_num)
                if ev["rng"] == ":":
                    latest_full_read_by_path.setdefault(norm_path, ref_num)
            latest_read_by_sha.setdefault(ev["sha"], ref_num)
            continue

        if kind == "text_block":
            later_ref = None
            if norm_path and norm_path in latest_write_by_path:
                later_ref = latest_write_by_path[norm_path]
            elif ev["sha"] in latest_block_by_sha:
                later_ref = latest_block_by_sha[ev["sha"]]
            if later_ref is not None:
                s, e = ev["span"]
                label = _basename_hint(ev["raw_path"]) or ev["raw_path"]
                text_block_targets[(ev["m_idx"], ev["p_idx"], s, e)] = (
                    label,
                    f"{label_unit} #{later_ref}",
                )
            latest_block_by_sha.setdefault(ev["sha"], ref_num)

    return resp_targets, text_block_targets


def _apply_text_block_dedups(
    text: str,
    m_idx: int,
    p_idx: int,
    targets: dict[tuple[int, int, int, int], tuple[str, str]],
) -> str:
    spans = [
        (s, e, info)
        for (tm, tp, s, e), info in targets.items()
        if tm == m_idx and tp == p_idx
    ]
    if not spans:
        return text
    spans.sort(key=lambda item: item[0])
    chunks: list[str] = []
    pos = 0
    for s, e, (label, ref_label) in spans:
        if s < pos:
            continue
        chunks.append(text[pos:s])
        chunks.append(f"[deduped/superseded: {label} — latest at {ref_label}]")
        pos = e
    chunks.append(text[pos:])
    return "".join(chunks)


def summarize_segment(
    messages: list[Any],
    *,
    text_threshold: int = DEFAULT_TEXT_THRESHOLD,
    response_budget: int = DEFAULT_RESPONSE_BUDGET,
    call_arg_budget: int = DEFAULT_CALL_ARG_BUDGET,
    call_arg_tier: str = DEFAULT_CALL_ARG_TIER,
    condense_fn: Condenser | None = None,
    msg_offset: int = 0,
    drop_old_thoughts: bool = False,
) -> tuple[list[Any], int, int]:
    """Summarize a message segment; deterministic for identical input."""
    condense_fn = condense_fn or _default_condense
    raw_chars = sum(len(_dumps(m)) for m in messages)
    resp_targets, text_block_targets = _plan_dedup_targets(messages, msg_offset=msg_offset, label_unit="msg")
    out_messages: list[Any] = []
    for m_idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            out_messages.append(msg)
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            out_messages.append(msg)
            continue
        new_parts: list[Any] = []
        dropped_thought = False
        for p_idx, p in enumerate(parts):
            if not isinstance(p, dict):
                new_parts.append(p)
                continue
            if drop_old_thoughts:
                if _is_droppable_unsigned_thought(p):
                    dropped_thought = True
                    continue
                if (
                    "functionCall" not in p
                    and "functionResponse" not in p
                    and ("thoughtSignature" in p or "thought_signature" in p)
                ):
                    if p.get("thought"):
                        dropped_thought = True
                        continue
                    p = {k: v for k, v in p.items() if k not in {"thoughtSignature", "thought_signature"}}
            dedup_hit = resp_targets.get((m_idx, p_idx))
            if dedup_hit is not None and isinstance(p.get("functionResponse"), dict):
                label, ref_label, orig_bytes = dedup_hit
                fr = dict(p["functionResponse"])
                fr["response"] = {
                    "frostbyte_mitm_dedup": True,
                    "original_bytes": orig_bytes,
                    "output": f"[deduped/superseded: {label} — latest at {ref_label}]",
                }
                candidate = {**p, "functionResponse": fr}
                if len(_dumps(candidate)) < len(_dumps(p)):
                    new_parts.append(candidate)
                    continue
            cur_part = p
            if (
                text_block_targets
                and not cur_part.get("thought")
                and not cur_part.get("thoughtSignature")
                and isinstance(cur_part.get("text"), str)
            ):
                deduped_text = _apply_text_block_dedups(cur_part["text"], m_idx, p_idx, text_block_targets)
                if deduped_text != cur_part["text"]:
                    cur_part = {**cur_part, "text": deduped_text}
            new_parts.append(
                _summarize_part(
                    cur_part,
                    text_threshold=text_threshold,
                    response_budget=response_budget,
                    call_arg_budget=call_arg_budget,
                    call_arg_tier=call_arg_tier,
                    condense_fn=condense_fn,
                )
            )
        if dropped_thought and not new_parts and parts:
            omitted = [{"text": "[thought omitted]"}]
            new_parts = omitted if len(_dumps(omitted)) < len(_dumps(parts)) else list(parts)
        out_messages.append({**msg, "parts": new_parts})
    out_chars = sum(len(_dumps(m)) for m in out_messages)
    return out_messages, raw_chars, out_chars


class FrozenPrefixStore:
    """Persisted prefix rewrites: prefix_hash -> {"len": k, "messages": [...]}."""

    def __init__(self, path: Path, max_entries: int = 64) -> None:
        self.path = path
        self.max_entries = max_entries
        self._data: dict[str, dict] = {}
        self._entry_json: dict[str, str] = {}
        self._sorted_desc: list[dict] = []
        self._load()

    def _rebuild_index(self) -> None:
        self._sorted_desc = sorted(self._data.values(), key=lambda e: -int(e.get("len", 0)))

    def _load(self) -> None:
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            if isinstance(data, dict):
                self._data = data
        self._data = {k: v for k, v in self._data.items() if isinstance(v, dict) and isinstance(v.get("messages"), list)}
        self._entry_json = {k: _dumps(v) for k, v in self._data.items()}
        self._rebuild_index()

    def entries(self) -> list[dict]:
        return self._sorted_desc

    def get(self, prefix_hash: str) -> dict | None:
        return self._data.get(prefix_hash)

    def touch(self, prefix_hash: str) -> None:
        """Promote an existing entry to most-recently-used in memory."""
        entry = self._data.pop(prefix_hash, None)
        if entry is not None:
            self._data[prefix_hash] = entry
        entry_json = self._entry_json.pop(prefix_hash, None)
        if entry_json is not None:
            self._entry_json[prefix_hash] = entry_json

    def put(
        self,
        prefix_hash: str,
        length: int,
        messages: list[Any],
        *,
        raw_chars: int = 0,
        out_chars: int = 0,
    ) -> None:
        existing = self._data.get(prefix_hash)
        if existing is not None and existing.get("len") == length and existing.get("messages") == messages:
            return
        entry = {
            "hash": prefix_hash,
            "len": length,
            "messages": messages,
            "raw_chars": raw_chars,
            "out_chars": out_chars,
        }
        self._data[prefix_hash] = entry
        self._entry_json[prefix_hash] = _dumps(entry)
        while len(self._data) > self.max_entries:
            evicted = next(iter(self._data))
            self._data.pop(evicted, None)
            self._entry_json.pop(evicted, None)
        self._rebuild_index()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{v}" for k, v in self._entry_json.items()) + "}"
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(self.path)


def _is_valid_cached_model_summary(val: str) -> bool:
    if not isinstance(val, str) or not val.strip():
        return False
    has_marker = MODEL_CONDENSE_MARKER in val[:80]
    body = val.split("\n", 1)[1].strip() if has_marker and "\n" in val else val.strip()
    if has_marker and len(body) < 12:
        return False
    if len(body) < 200 and (
        body.count("[") != body.count("]")
        or body.count("(") != body.count(")")
        or (body.count("`") % 2 == 1)
    ):
        return False
    return True


class ModelSummaryStore:
    """Persisted LRU store of pre-send condensed model replies (cache_key -> text)."""

    def __init__(self, path: Path | None = None, max_entries: int = 2048) -> None:
        self.path = path
        self.max_entries = max(16, int(max_entries))
        self._data: OrderedDict[str, str] = OrderedDict()
        self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, str) and _is_valid_cached_model_summary(v):
                    self._data[k] = v
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def get(self, key: str) -> str | None:
        val = self._data.get(key)
        if val is not None:
            if not _is_valid_cached_model_summary(val):
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
        return val

    def put(self, key: str, summary: str) -> None:
        if not key or not summary:
            return
        if self._data.get(key) == summary:
            self._data.move_to_end(key)
            return
        self._data[key] = summary
        self._data.move_to_end(key)
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(dict(self._data), ensure_ascii=False, separators=(",", ":"))
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(self.path)


def model_reply_cache_key(raw_text: str, budget: int) -> str:
    """Deterministic key for a raw model text part and target summary budget."""
    h = hashlib.sha256()
    h.update(f"model_presend:v1:{int(budget)}:".encode("utf-8"))
    h.update(raw_text.encode("utf-8"))
    return h.hexdigest()[:32]


def _extract_prev_user_context(contents: list[Any], model_idx: int, max_chars: int = 600) -> str:
    for j in range(model_idx - 1, -1, -1):
        msg = contents[j]
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        texts: list[str] = []
        for p in msg.get("parts") or []:
            if not isinstance(p, dict) or p.get("thought"):
                continue
            t = p.get("text")
            if isinstance(t, str) and t.strip():
                cleaned = _clean_user_request_text(t)
                if cleaned:
                    texts.append(cleaned)
        if texts:
            joined = "\n".join(texts).strip()
            return joined[:max_chars]
        break
    return ""


def build_model_reply_condense_prompt(
    reply_text: str,
    *,
    budget: int = DEFAULT_MODEL_CONDENSE_BUDGET,
    prev_user_text: str = "",
) -> str:
    """Build a focused prompt to summarize a prior assistant reply without losing continuity."""
    budget = max(300, int(budget))
    max_input = 36_000
    src = reply_text.strip()
    if len(src) > max_input:
        head = int(max_input * 0.6)
        tail = max_input - head - 48
        src = src[:head] + "\n...[middle omitted]...\n" + src[-tail:]
    ctx_block = f"Preceding user prompt (context):\n{prev_user_text.strip()}\n\n" if prev_user_text.strip() else ""
    return (
        f"Compress the assistant's prior reply below into a crisp, faithful summary strictly under {budget} characters.\n"
        "Preserve verbatim: exact file paths, symbol/function/class names, line numbers, error messages, config keys/values, "
        "metrics/numbers, code changes/commands executed, final conclusions/answers, and open next steps or questions.\n"
        "Keep it coherent so follow-up turns continue seamlessly without contradicting or forgetting what was answered.\n"
        "Strip filler, repetition, and decorative prose. Output ONLY the compressed summary text.\n\n"
        f"{ctx_block}"
        f"Assistant reply to compress ({len(reply_text)} chars):\n{src}"
    )


def condense_model_reply_deterministic(text: str, *, budget: int = DEFAULT_MODEL_CONDENSE_BUDGET) -> str:
    """Zero-token deterministic fallback summary for an oversized model reply."""
    budget = max(300, int(budget))
    out = select_key_lines(text, budget).strip()
    if not out:
        out = text.strip()
    if len(out) > budget:
        head = max(120, int(budget * 0.65))
        tail = max(80, budget - head - 16)
        out = out[:head].rstrip() + "\n...[trimmed]...\n" + out[-tail:].lstrip()
    return out


def wrap_condensed_model_reply(raw_text: str, summary_body: str) -> str:
    """Wrap a condensed model reply with a compact header that prevents re-condensation."""
    body = summary_body.strip()
    return f"{MODEL_CONDENSE_MARKER}: {len(raw_text)}->{len(body)} chars]\n{body}"


def find_condensable_model_parts(
    contents: list[Any],
    *,
    min_chars: int,
    budget: int,
    model_summary_store: ModelSummaryStore | None = None,
) -> list[dict[str, Any]]:
    """Return uncached frontier model text parts eligible for pre-send condensation."""
    if min_chars <= 0 or not isinstance(contents, list) or len(contents) < 3:
        return []
    frontier_start = max(0, len(contents) - 2)
    items: list[dict[str, Any]] = []
    for idx in range(frontier_start, len(contents)):
        msg = contents[idx]
        if not isinstance(msg, dict) or msg.get("role") != "model":
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        prev_user = _extract_prev_user_context(contents, idx)
        for p_idx, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            if (
                part.get("thought")
                or "functionCall" in part
                or "functionResponse" in part
                or part.get("inlineData") is not None
                or part.get("fileData") is not None
            ):
                continue
            raw_text = part.get("text")
            if not isinstance(raw_text, str) or len(raw_text) < min_chars:
                continue
            if MODEL_CONDENSE_MARKER in raw_text[:80]:
                continue
            ckey = model_reply_cache_key(raw_text, budget)
            if model_summary_store is not None and model_summary_store.get(ckey) is not None:
                continue
            items.append({
                "msg_idx": idx,
                "part_idx": p_idx,
                "cache_key": ckey,
                "raw_text": raw_text,
                "prev_user_text": prev_user,
            })
    return items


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
        if not part.get("thought") and isinstance(part.get("text"), str) and part["text"].strip():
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


def is_complete_compaction_boundary(contents: list[Any]) -> bool:
    """Require a finished model answer and paired tool calls before a new user turn."""
    if len(contents) < 3 or not is_fresh_user_text_turn(contents[-1]):
        return False
    previous = contents[-2]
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
    return _all_tool_calls_balanced(contents[:-1])


_USER_REQ_TAG_RE = re.compile(r"(?is)<USER_REQUEST>(.*?)</USER_REQUEST>")
_ADDITIONAL_META_RE = re.compile(r"(?is)<ADDITIONAL_METADATA>.*?(?:</ADDITIONAL_METADATA>|\Z)")
_SYSTEM_MSG_BLOCK_RE = re.compile(r"(?is)<SYSTEM_MESSAGE>.*?(?:</SYSTEM_MESSAGE>|\Z)")
_SYSTEM_MSG_PREAMBLE_RE = re.compile(
    r"(?im)^The following is a <SYSTEM_MESSAGE> not actually sent by the user\..*$"
)
_IDE_STATE_LINE_RE = re.compile(
    r"(?im)^(?:"
    r"The current local time is:.*"
    r"|The user's current state is as follows:\s*"
    r"|Active Document:.*"
    r"|Cursor is on line:.*"
    r"|Selected text:.*"
    r"|</?(?:USER_REQUEST|ADDITIONAL_METADATA|SYSTEM_MESSAGE)>\s*"
    r")$"
)
_MODEL_SETTING_NOTICE_RE = re.compile(
    r"(?is)The user changed setting `Model Selection`.*?exact string\."
)


def _clean_user_request_text(text: str) -> str:
    """Strip IDE XML wrappers and cursor metadata so user intent survives compaction."""
    if not text:
        return ""
    cleaned = _ADDITIONAL_META_RE.sub("", text)
    cleaned = _SYSTEM_MSG_BLOCK_RE.sub("", cleaned)
    cleaned = _SYSTEM_MSG_PREAMBLE_RE.sub("", cleaned)
    cleaned = _MODEL_SETTING_NOTICE_RE.sub("", cleaned)
    req_matches = [m.strip() for m in _USER_REQ_TAG_RE.findall(cleaned) if m.strip()]
    if req_matches:
        cleaned = "\n".join(req_matches)
    lines = [
        ln.strip()
        for ln in cleaned.splitlines()
        if ln.strip() and not _IDE_STATE_LINE_RE.match(ln.strip())
    ]
    return "\n".join(lines).strip()


def _find_compaction_target(
    contents: list[Any],
    keep_recent_turns: int = DEFAULT_COMPACT_KEEP_RECENT_TURNS,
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

    if is_complete_compaction_boundary(contents):
        if keep == 0:
            return n - 1
        start_idx = n - 2
    elif is_fresh_user_text_turn(contents[-1]):
        anchor = 0
        for idx in range(n - 2, 0, -1):
            if not is_fresh_user_text_turn(contents[idx]):
                break
            if is_complete_compaction_boundary(contents[: idx + 1]):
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
        if is_fresh_user_text_turn(contents[idx]) and is_complete_compaction_boundary(contents[: idx + 1]):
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


def _resolve_mcp_tool(name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if name == "call_mcp_tool" and isinstance(args, dict):
        sub_name = str(args.get("ToolName") or args.get("tool_name") or "").strip()
        sub_args = args.get("Arguments") if isinstance(args.get("Arguments"), dict) else args
        if sub_name:
            return sub_name, sub_args
    return name, args


def _extract_path_from_args(args: dict[str, Any]) -> str:
    for pk in ("Path", "path", "TargetFile", "AbsolutePath", "file", "file_path"):
        pv = args.get(pk)
        if isinstance(pv, str) and pv.strip():
            return pv.strip()
    nested = args.get("Arguments")
    if isinstance(nested, dict):
        for pk in ("Path", "path", "TargetFile", "AbsolutePath", "file", "file_path"):
            pv = nested.get(pk)
            if isinstance(pv, str) and pv.strip():
                return pv.strip()
    return ""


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


def build_compaction_pair(
    segment: list[Any],
    *,
    budget: int = DEFAULT_COMPACT_SUMMARY_BUDGET,
    single_user_message: bool = False,
    prior_summary: str | None = None,
    raw_segment: list[Any] | None = None,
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
    if signals["reads"]:
        write_items = [*write_items, "- Read files: " + ", ".join(f"`{p}`" for p in signals["reads"][-20:])]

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
    max_input_chars: int = 48_000,
    prior_summary: str | None = None,
    raw_segment: list[Any] | None = None,
) -> str:
    """Build a compact prompt for a small LLM to summarize ``segment`` into a structured handoff."""
    budget = max(512, int(budget))
    det_pair, _ = build_compaction_pair(
        segment,
        budget=min(budget, 4_000),
        prior_summary=None,
        raw_segment=raw_segment,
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
                snippets.append(f"[{idx}:{role}:call] {_format_call_preview(name, args, max_len=360)}")
                continue
            fr = part.get("functionResponse")
            if isinstance(fr, dict):
                name = str(fr.get("name", ""))
                resp_text = _extract_response_text(fr.get("response"), budget=600)
                out = select_key_lines(resp_text, 500) if resp_text else "(empty)"
                snippets.append(f"[{idx}:{role}:result:{name}] {_WS_RE.sub(' ', out.strip())[:520]}")
                continue
            txt = part.get("text")
            if isinstance(txt, str) and txt.strip():
                if part.get("thought"):
                    snippets.append(f"[{idx}:{role}:thought] {_WS_RE.sub(' ', txt.strip())[:320]}")
                else:
                    clean_txt = _clean_user_request_text(txt) if role == "user" else txt.strip()
                    if clean_txt:
                        snippets.append(f"[{idx}:{role}] {clean_txt[:1200]}")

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

    prior_clean = (prior_summary or "").strip()
    if prior_clean:
        return (
            "Update the Prior State Handoff with the new turns below into a concise, factual state handoff "
            f"(strictly under {budget} characters). Carry forward still-active user goals, constraints, "
            "architectural decisions, exact file paths/symbols modified or verified, command/test/tool outcomes, "
            "and open tasks from Prior State unless completed or superseded in the new turns. Do not invent details.\n\n"
            f"### Prior State Handoff\n{prior_clean}\n\n"
            f"### Extracted Signals (New Turns)\n{det_summary}\n\n"
            f"### Conversation Excerpts (New Turns)\n{transcript}"
        )

    return (
        "Summarize this coding conversation segment into a concise, factual state handoff "
        f"(strictly under {budget} characters). Preserve: user goals, key architectural decisions, "
        "exact file paths/symbols modified or verified, command/test/tool outcomes, and open tasks. "
        "Do not invent details.\n\n"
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


class PrefixRewriter:
    """Serves stable rewrites of history prefixes, extending the boundary lazily."""

    def __init__(
        self,
        store: FrozenPrefixStore,
        *,
        compact_store: FrozenPrefixStore | None = None,
        tail_keep: int = DEFAULT_TAIL_KEEP,
        min_messages: int = DEFAULT_MIN_MESSAGES,
        min_chars: int = DEFAULT_MIN_CHARS,
        extend_min: int = DEFAULT_EXTEND_MIN,
        extend_min_chars: int = DEFAULT_EXTEND_MIN_CHARS,
        extend_force_chars: int = DEFAULT_EXTEND_FORCE_CHARS,
        text_threshold: int = DEFAULT_TEXT_THRESHOLD,
        response_budget: int = DEFAULT_RESPONSE_BUDGET,
        call_arg_budget: int = DEFAULT_CALL_ARG_BUDGET,
        call_arg_tier: str = DEFAULT_CALL_ARG_TIER,
        tail_eager_min_chars: int = DEFAULT_TAIL_EAGER_MIN_CHARS,
        presend_condense_min_chars: int = 0,
        tail_read_dedup: bool = False,
        model_condense_min_chars: int = 0,
        model_condense_budget: int = DEFAULT_MODEL_CONDENSE_BUDGET,
        model_summary_store: ModelSummaryStore | None = None,
        model_condense_fn: Callable[[str, int, str], str] | None = None,
        min_rewrite_savings_chars: int = DEFAULT_MIN_REWRITE_SAVINGS_CHARS,
        drop_old_thoughts: bool = False,
        condense_fn: Condenser | None = None,
    ) -> None:
        self.store = store
        self.compact_store = compact_store
        self.tail_keep = tail_keep
        self.min_messages = min_messages
        self.min_chars = min_chars
        self.extend_min = extend_min
        self.extend_min_chars = extend_min_chars
        self.extend_force_chars = extend_force_chars
        self.text_threshold = text_threshold
        self.response_budget = response_budget
        self.call_arg_budget = call_arg_budget
        self.call_arg_tier = call_arg_tier
        self.tail_eager_min_chars = max(0, int(tail_eager_min_chars))
        self.presend_condense_min_chars = max(0, int(presend_condense_min_chars))
        self.tail_read_dedup = bool(tail_read_dedup)
        self.model_condense_min_chars = max(0, int(model_condense_min_chars))
        self.model_condense_budget = max(300, int(model_condense_budget))
        self.model_summary_store = model_summary_store
        self.model_condense_fn = model_condense_fn
        self.min_rewrite_savings_chars = max(0, int(min_rewrite_savings_chars))
        self.drop_old_thoughts = bool(drop_old_thoughts)
        self.condense_fn = condense_fn
        self._tail_response_cache: OrderedDict[bytes, tuple[dict[str, Any], int, int]] = OrderedDict()
        self._model_summary_cache: OrderedDict[str, str] = OrderedDict()

    def _rewrite(
        self,
        messages: list[Any],
        *,
        msg_offset: int = 0,
        drop_old_thoughts: bool | None = None,
    ) -> tuple[list[Any], int, int]:
        eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
        return summarize_segment(
            messages,
            text_threshold=self.text_threshold,
            response_budget=self.response_budget,
            call_arg_budget=self.call_arg_budget,
            call_arg_tier=self.call_arg_tier,
            condense_fn=self.condense_fn,
            msg_offset=msg_offset,
            drop_old_thoughts=eff_drop,
        )

    def _find_best(self, hashes: list[str], limit: int) -> dict | None:
        for entry in self.store.entries():
            k = entry["len"]
            if 0 < k <= limit and entry.get("hash") == hashes[k - 1]:
                h = entry.get("hash")
                if isinstance(h, str):
                    self.store.touch(h)
                return entry
        return None

    def _summarize_parts_list(
        self,
        parts: list[Any],
        *,
        protected_part: Any = None,
        drop_old_thoughts: bool = False,
    ) -> tuple[list[Any], int, int]:
        condense_fn = self.condense_fn or _default_condense
        raw_chars = sum(len(_dumps(p)) for p in parts)
        resp_targets, text_block_targets = _plan_dedup_targets(
            [{"parts": parts}], msg_offset=0, label_unit="part"
        )
        out_parts: list[Any] = []
        dropped_thought = False
        for p_idx, p in enumerate(parts):
            if not isinstance(p, dict) or p is protected_part:
                out_parts.append(p)
                continue
            if drop_old_thoughts:
                if _is_droppable_unsigned_thought(p):
                    dropped_thought = True
                    continue
                if (
                    "functionCall" not in p
                    and "functionResponse" not in p
                    and ("thoughtSignature" in p or "thought_signature" in p)
                ):
                    if p.get("thought"):
                        dropped_thought = True
                        continue
                    p = {k: v for k, v in p.items() if k not in {"thoughtSignature", "thought_signature"}}
            dedup_hit = resp_targets.get((0, p_idx))
            if dedup_hit is not None and isinstance(p.get("functionResponse"), dict):
                label, ref_label, orig_bytes = dedup_hit
                fr = dict(p["functionResponse"])
                fr["response"] = {
                    "frostbyte_mitm_dedup": True,
                    "original_bytes": orig_bytes,
                    "output": f"[deduped/superseded: {label} — latest at {ref_label}]",
                }
                candidate = {**p, "functionResponse": fr}
                if len(_dumps(candidate)) < len(_dumps(p)):
                    out_parts.append(candidate)
                    continue
            cur_part = p
            if (
                text_block_targets
                and not cur_part.get("thought")
                and not cur_part.get("thoughtSignature")
                and isinstance(cur_part.get("text"), str)
            ):
                deduped_text = _apply_text_block_dedups(cur_part["text"], 0, p_idx, text_block_targets)
                if deduped_text != cur_part["text"]:
                    cur_part = {**cur_part, "text": deduped_text}
            out_parts.append(
                _summarize_part(
                    cur_part,
                    text_threshold=self.text_threshold,
                    response_budget=self.response_budget,
                    call_arg_budget=self.call_arg_budget,
                    call_arg_tier=self.call_arg_tier,
                    condense_fn=condense_fn,
                )
            )
        if dropped_thought and not out_parts and parts:
            omitted = [{"text": "[thought omitted]"}]
            out_parts = omitted if len(_dumps(omitted)) < len(_dumps(parts)) else list(parts)
        out_chars = sum(len(_dumps(p)) for p in out_parts)
        return out_parts, raw_chars, out_chars

    def _summarize_tail_oversized(
        self, parts: list[Any], *, protected_part: Any = None
    ) -> list[Any]:
        condense_fn = self.condense_fn or _default_condense
        threshold = max(self.min_chars // 2, self.response_budget * 2)
        out: list[Any] = []
        for p in parts:
            if p is not protected_part and isinstance(p, dict) and len(_dumps(p)) > threshold:
                out.append(
                    _summarize_part(
                        p,
                        text_threshold=self.text_threshold,
                        response_budget=self.response_budget,
                        call_arg_budget=self.call_arg_budget,
                        call_arg_tier=self.call_arg_tier,
                        condense_fn=condense_fn,
                    )
                )
            else:
                out.append(p)
        return out

    def _apply_parts_frozen(
        self,
        msg: Any,
        *,
        tail_parts: int = DEFAULT_TAIL_PARTS,
        protect_latest_response: bool = False,
        drop_old_thoughts: bool | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        """Freeze rewritten parts[:cutoff] in FrozenPrefixStore for n < 3 payloads."""
        eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list) or not msg["parts"]:
            return msg, {"boundary": 0, "fresh": False, "extended": False, "raw_chars": 0, "out_chars": 0, "prefix_saved_chars": 0}
        parts = msg["parts"]
        protected_part = next(
            (p for p in reversed(parts) if isinstance(p, dict) and "functionResponse" in p),
            None,
        ) if protect_latest_response else None
        if len(parts) <= tail_parts:
            # One-shot 1-2 part payload: condense without polluting FrozenPrefixStore.
            new_parts, raw_c, out_c = self._summarize_parts_list(
                parts, protected_part=protected_part, drop_old_thoughts=eff_drop
            )
            changed = out_c < raw_c
            return {**msg, "parts": new_parts if changed else parts}, {
                "boundary": len(parts) if changed else 0,
                "parts_tail_start": len(parts) if changed else 0,
                "fresh": changed,
                "extended": False,
                "raw_chars": raw_c if changed else 0,
                "out_chars": out_c if changed else 0,
                "prefix_saved_chars": 0,
            }
        cutoff = max(0, len(parts) - tail_parts)
        if cutoff == 0:
            new_tail = self._summarize_tail_oversized(parts, protected_part=protected_part)
            raw_c = sum(len(_dumps(p)) for p in parts)
            out_c = sum(len(_dumps(p)) for p in new_tail)
            return {**msg, "parts": new_tail}, {
                "boundary": 0,
                "parts_tail_start": 0,
                "fresh": out_c < raw_c,
                "extended": False,
                "raw_chars": raw_c if out_c < raw_c else 0,
                "out_chars": out_c if out_c < raw_c else 0,
                "prefix_saved_chars": 0,
            }

        p_hashes = prefix_hashes(parts, seed=b"parts\x00")
        best = self._find_best(p_hashes, len(parts))
        if best is None:
            head_parts, raw_c, out_c = self._summarize_parts_list(
                parts[:cutoff], protected_part=protected_part, drop_old_thoughts=eff_drop
            )
            self.store.put(p_hashes[cutoff - 1], cutoff, head_parts, raw_chars=raw_c, out_chars=out_c)
            tail_out = self._summarize_tail_oversized(parts[cutoff:], protected_part=protected_part)
            return {**msg, "parts": head_parts + tail_out}, {
                "boundary": cutoff,
                "parts_tail_start": len(head_parts),
                "fresh": True,
                "extended": False,
                "raw_chars": raw_c,
                "out_chars": out_c,
                "prefix_saved_chars": 0,
            }

        k = best["len"]
        if k >= cutoff or (cutoff - k < self.extend_min):
            saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
            return {**msg, "parts": best["messages"] + parts[k:]}, {
                "boundary": k,
                "parts_tail_start": len(best["messages"]),
                "fresh": False,
                "extended": False,
                "raw_chars": 0,
                "out_chars": 0,
                "prefix_saved_chars": saved,
            }

        seg, raw_c, out_c = self._summarize_parts_list(
            parts[k:cutoff], protected_part=protected_part, drop_old_thoughts=eff_drop
        )
        combined = best["messages"] + seg
        total_raw = int(best.get("raw_chars", 0)) + raw_c
        total_out = int(best.get("out_chars", 0)) + out_c
        self.store.put(p_hashes[cutoff - 1], cutoff, combined, raw_chars=total_raw, out_chars=total_out)
        tail_out = self._summarize_tail_oversized(parts[cutoff:], protected_part=protected_part)
        return {**msg, "parts": combined + tail_out}, {
            "boundary": cutoff,
            "parts_tail_start": len(combined),
            "fresh": False,
            "extended": True,
            "raw_chars": raw_c,
            "out_chars": out_c,
            "prefix_saved_chars": 0,
        }

    def _apply_tail_eager_responses(
        self, rewritten: list[Any], start: int
    ) -> tuple[list[Any], bool, int, int]:
        """Condense large command responses in ``rewritten[start:-1]`` while protecting ``rewritten[-1]``."""
        if self.tail_eager_min_chars <= 0:
            return rewritten, False, 0, 0
        out_contents: list[Any] | None = None
        raw_chars = out_chars = 0
        condense_fn = self.condense_fn or _default_condense
        # The newest tool result must reach the model once before any condensation.
        for idx in range(start, len(rewritten) - 1):
            msg = rewritten[idx]
            if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
                continue
            new_parts: list[Any] | None = None
            for part_idx, part in enumerate(msg["parts"]):
                if not isinstance(part, dict) or set(part) != {"functionResponse"}:
                    continue
                fr = part["functionResponse"]
                if not isinstance(fr, dict) or fr.get("name") not in _EAGER_RESPONSE_TOOL_NAMES:
                    continue
                raw_rendered = _dumps(part)
                if len(raw_rendered) < self.tail_eager_min_chars:
                    continue
                cache_key = hashlib.sha256(raw_rendered.encode("utf-8")).digest()
                cached = self._tail_response_cache.get(cache_key)
                if cached is None:
                    new_part = _summarize_part(
                        part,
                        text_threshold=self.text_threshold,
                        response_budget=self.response_budget,
                        condense_fn=condense_fn,
                        call_arg_budget=self.call_arg_budget,
                        call_arg_tier=self.call_arg_tier,
                    )
                    if new_part == part:
                        continue
                    out_len = len(_dumps(new_part))
                    if (raw_rendered_len := len(raw_rendered)) - out_len < max(
                        self.tail_eager_min_chars // 2, raw_rendered_len // 2
                    ):
                        continue
                    cached = (new_part, raw_rendered_len, out_len)
                    self._tail_response_cache[cache_key] = cached
                    if len(self._tail_response_cache) > 128:
                        self._tail_response_cache.popitem(last=False)
                else:
                    self._tail_response_cache.move_to_end(cache_key)
                new_part, raw_len, out_len = cached
                if new_parts is None:
                    new_parts = list(msg["parts"])
                new_parts[part_idx] = new_part
                raw_chars += raw_len
                out_chars += out_len
            if new_parts is not None:
                if out_contents is None:
                    out_contents = list(rewritten)
                out_contents[idx] = {**msg, "parts": new_parts}

        if out_contents is None:
            return rewritten, False, 0, 0
        return out_contents, True, raw_chars, out_chars

    def _apply_tail_presend_and_dedup(
        self, rewritten: list[Any], start: int
    ) -> tuple[list[Any], bool, int, int]:
        """Forward-stable tail read-dedup & pre-send condensation for noisy non-read tools.

        Never mutates an earlier message; later duplicates point backward so the prefix cache
        remains 100% invariant across subsequent turns.
        """
        if (
            self.presend_condense_min_chars <= 0
            and not self.tail_read_dedup
            and self.model_condense_min_chars <= 0
        ):
            return rewritten, False, 0, 0
        out_contents: list[Any] | None = None
        raw_chars = out_chars = 0
        condense_fn = self.condense_fn or _default_condense

        pending_by_id: dict[str, tuple[str, str, str, str]] = {}
        pending_by_name: dict[str, list[tuple[str, str, str]]] = {}
        pending_curated_by_id: dict[str, bool] = {}
        pending_curated_by_name: dict[str, list[bool]] = {}
        seen_full: dict[str, int] = {}
        seen_rng: dict[tuple[str, str], int] = {}
        seen_sha: dict[tuple[str, str], int] = {}

        for idx in range(start, len(rewritten)):
            msg = rewritten[idx]
            if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
                continue
            new_parts: list[Any] | None = None
            for part_idx, part in enumerate(msg["parts"]):
                if not isinstance(part, dict):
                    continue
                fc = part.get("functionCall")
                if isinstance(fc, dict):
                    fc_name = str(fc.get("name", ""))
                    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    if fc_name in _CURATED_CHECK_TOOL_NAMES:
                        is_curated = _is_curated_frostbyte_call(fc_name, args)
                        fc_id = fc.get("id")
                        if isinstance(fc_id, str) and fc_id:
                            pending_curated_by_id[fc_id] = is_curated
                        else:
                            pending_curated_by_name.setdefault(fc_name, []).append(is_curated)
                    if self.tail_read_dedup:
                        eff_name, eff_args = _resolve_mcp_tool(fc_name, args)
                        raw_path = _extract_path_from_args(eff_args)
                        norm_path = _norm_dedup_path(raw_path)
                        if eff_name in _WRITE_TOOL_NAMES and norm_path:
                            seen_full.pop(norm_path, None)
                            for k_rng in [k for k in seen_rng if k[0] == norm_path]:
                                seen_rng.pop(k_rng, None)
                            for k_sha in [k for k in seen_sha if k[0] == norm_path]:
                                seen_sha.pop(k_sha, None)
                        elif eff_name in _READ_TOOL_NAMES:
                            rng = _extract_read_range_from_args(eff_args)
                            fc_id = fc.get("id")
                            if isinstance(fc_id, str) and fc_id:
                                pending_by_id[fc_id] = (eff_name, norm_path, raw_path, rng)
                            else:
                                pending_by_name.setdefault(fc_name, []).append((norm_path, raw_path, rng))
                        elif fc_name == "call_mcp_tool" and not (isinstance(fc.get("id"), str) and fc.get("id")):
                            pending_by_name.setdefault(fc_name, []).append(None)
                    continue

                if (
                    self.model_condense_min_chars > 0
                    and msg.get("role") == "model"
                    and not part.get("thought")
                    and "functionCall" not in part
                    and "functionResponse" not in part
                    and part.get("inlineData") is None
                    and part.get("fileData") is None
                    and isinstance(part.get("text"), str)
                ):
                    raw_text = part["text"]
                    if len(raw_text) >= self.model_condense_min_chars and MODEL_CONDENSE_MARKER not in raw_text[:80]:
                        ckey = model_reply_cache_key(raw_text, self.model_condense_budget)
                        wrapped = (
                            self.model_summary_store.get(ckey)
                            if self.model_summary_store is not None
                            else None
                        )
                        if wrapped is None:
                            wrapped = self._model_summary_cache.get(ckey)
                            if wrapped is not None:
                                self._model_summary_cache.move_to_end(ckey)
                        if wrapped is None and idx >= len(rewritten) - 2:
                            prev_user = _extract_prev_user_context(rewritten, idx)
                            body_text = ""
                            if self.model_condense_fn is not None:
                                try:
                                    body_text = (
                                        self.model_condense_fn(raw_text, self.model_condense_budget, prev_user) or ""
                                    ).strip()
                                except Exception:
                                    body_text = ""
                            if (
                                not body_text
                                or len(body_text) >= int(len(raw_text) * 0.75)
                                or len(raw_text) - len(body_text) < 400
                            ):
                                body_text = condense_model_reply_deterministic(
                                    raw_text, budget=self.model_condense_budget
                                )
                            candidate_wrapped = wrap_condensed_model_reply(raw_text, body_text)
                            min_savings = max(300, self.model_condense_min_chars // 4)
                            if (
                                len(candidate_wrapped) < int(len(raw_text) * 0.80)
                                and len(raw_text) - len(candidate_wrapped) >= min_savings
                            ):
                                wrapped = candidate_wrapped
                                if self.model_summary_store is not None:
                                    self.model_summary_store.put(ckey, wrapped)
                                self._model_summary_cache[ckey] = wrapped
                                cache_cap = (
                                    max(2048, self.model_summary_store.max_entries)
                                    if self.model_summary_store is not None
                                    else 2048
                                )
                                if len(self._model_summary_cache) > cache_cap:
                                    self._model_summary_cache.popitem(last=False)
                        if wrapped is not None and len(wrapped) < len(raw_text):
                            raw_part_len = len(_dumps(part))
                            new_part = {
                                k: v
                                for k, v in part.items()
                                if k not in {"thoughtSignature", "thought_signature"}
                            }
                            new_part["text"] = wrapped
                            out_part_len = len(_dumps(new_part))
                            if new_parts is None:
                                new_parts = list(msg["parts"])
                            new_parts[part_idx] = new_part
                            raw_chars += raw_part_len
                            out_chars += out_part_len
                            continue

                if set(part) != {"functionResponse"}:
                    continue
                fr = part["functionResponse"]
                if not isinstance(fr, dict):
                    continue
                fr_name = str(fr.get("name", ""))

                fr_id = fr.get("id")
                is_mcp_read = fr_name == "call_mcp_tool" and (
                    (isinstance(fr_id, str) and fr_id in pending_by_id)
                    or bool(pending_by_name.get("call_mcp_tool"))
                )
                if self.tail_read_dedup and (fr_name in _READ_TOOL_NAMES or is_mcp_read):
                    norm_path = ""
                    raw_path = ""
                    rng = ":"
                    eff_fr_name = fr_name
                    if isinstance(fr_id, str) and fr_id and fr_id in pending_by_id:
                        eff_fr_name, norm_path, raw_path, rng = pending_by_id.pop(fr_id)
                    elif pending_by_name.get(fr_name):
                        item = pending_by_name[fr_name].pop(0)
                        if item is None:
                            is_mcp_read = False
                        else:
                            norm_path, raw_path, rng = item
                    if fr_name in _READ_TOOL_NAMES or is_mcp_read:
                        resp = fr.get("response")
                        fb_path, fb_rng = _extract_read_meta_from_response(resp)
                        if not raw_path and fb_path:
                            raw_path = fb_path
                            norm_path = _norm_dedup_path(raw_path)
                        if rng == ":" and fb_rng:
                            rng = fb_rng
                        raw_rendered = _dumps(part)
                        resp_rendered = resp if isinstance(resp, str) else _dumps(resp)
                        if len(resp_rendered) >= 400 and "[deduped" not in resp_rendered[:80]:
                            sha16 = hashlib.sha256(resp_rendered.encode("utf-8")).hexdigest()[:16]
                            prior_idx: int | None = None
                            if norm_path:
                                prior_idx = next(
                                    (
                                        cand
                                        for cand in (
                                            seen_full.get(norm_path),
                                            seen_rng.get((norm_path, rng)),
                                            seen_sha.get((norm_path, sha16)),
                                        )
                                        if cand is not None
                                    ),
                                    None,
                                )
                            elif sha16:
                                prior_idx = seen_sha.get(("", sha16))
                            if prior_idx is not None and prior_idx < idx:
                                label = raw_path or eff_fr_name
                                if rng and rng != ":":
                                    label = f"{label}:{rng}"
                                stub = f"[deduped: {label} identical to verbatim read at msg #{prior_idx + 1}]"
                                new_part = {"functionResponse": {**fr, "response": {"output": stub}}}
                                out_len = len(_dumps(new_part))
                                if len(raw_rendered) - out_len >= 200:
                                    if new_parts is None:
                                        new_parts = list(msg["parts"])
                                    new_parts[part_idx] = new_part
                                    raw_chars += len(raw_rendered)
                                    out_chars += out_len
                                    continue
                            if norm_path:
                                if rng == ":":
                                    seen_full.setdefault(norm_path, idx)
                                seen_rng.setdefault((norm_path, rng), idx)
                                seen_sha.setdefault((norm_path, sha16), idx)
                            else:
                                seen_sha.setdefault(("", sha16), idx)
                        continue

                is_curated_cmd = False
                if fr_name in _CURATED_CHECK_TOOL_NAMES:
                    fr_id = fr.get("id")
                    if isinstance(fr_id, str) and fr_id and fr_id in pending_curated_by_id:
                        is_curated_cmd = pending_curated_by_id.pop(fr_id)
                    elif pending_curated_by_name.get(fr_name):
                        is_curated_cmd = pending_curated_by_name[fr_name].pop(0)
                if is_curated_cmd or self.presend_condense_min_chars <= 0 or fr_name not in _PRESEND_CONDENSE_TOOL_NAMES:
                    continue
                raw_rendered = _dumps(part)
                if len(raw_rendered) < self.presend_condense_min_chars:
                    continue
                cache_key = hashlib.sha256(b"presend:" + raw_rendered.encode("utf-8")).digest()
                cached = self._tail_response_cache.get(cache_key)
                if cached is None:
                    new_part = _summarize_part(
                        part,
                        text_threshold=self.text_threshold,
                        response_budget=max(self.response_budget, 600),
                        condense_fn=condense_fn,
                        call_arg_budget=self.call_arg_budget,
                        call_arg_tier=self.call_arg_tier,
                    )
                    if new_part == part:
                        continue
                    out_len = len(_dumps(new_part))
                    raw_len = len(raw_rendered)
                    if raw_len - out_len < max(self.presend_condense_min_chars // 2, raw_len // 2):
                        continue
                    cached = (new_part, raw_len, out_len)
                    self._tail_response_cache[cache_key] = cached
                    if len(self._tail_response_cache) > 128:
                        self._tail_response_cache.popitem(last=False)
                else:
                    self._tail_response_cache.move_to_end(cache_key)
                new_part, raw_len, out_len = cached
                if new_parts is None:
                    new_parts = list(msg["parts"])
                new_parts[part_idx] = new_part
                raw_chars += raw_len
                out_chars += out_len

            if new_parts is not None:
                if out_contents is None:
                    out_contents = list(rewritten)
                out_contents[idx] = {**msg, "parts": new_parts}

        if out_contents is None:
            return rewritten, False, 0, 0
        return out_contents, True, raw_chars, out_chars

    def _apply_tail_drop_old_thoughts(
        self,
        rewritten: list[Any],
        start: int,
    ) -> tuple[list[Any], bool, int, int]:
        """Strip old thought parts and non-FC thoughtSignatures from model turns before the latest message."""
        if len(rewritten) < 2:
            return rewritten, False, 0, 0
        out_contents: list[Any] | None = None
        raw_chars = 0
        out_chars = 0
        limit = len(rewritten) - 1
        for idx in range(max(0, start), limit):
            msg = rewritten[idx]
            if not isinstance(msg, dict) or msg.get("role") != "model":
                continue
            parts = msg.get("parts")
            if not isinstance(parts, list) or not parts:
                continue
            new_parts: list[Any] = []
            changed = False
            dropped_any = False
            for part in parts:
                if isinstance(part, dict):
                    has_fc_or_fr = "functionCall" in part or "functionResponse" in part
                    if part.get("thought") and not has_fc_or_fr:
                        changed = True
                        dropped_any = True
                        continue
                    if "thoughtSignature" in part and not has_fc_or_fr:
                        stripped = {k: v for k, v in part.items() if k != "thoughtSignature"}
                        if stripped:
                            new_parts.append(stripped)
                        else:
                            dropped_any = True
                        changed = True
                        continue
                new_parts.append(part)
            if not changed:
                continue
            if dropped_any and not new_parts:
                new_parts = [{"text": "[thought omitted]"}]
            new_msg = {**msg, "parts": new_parts}
            orig_len = len(_dumps(msg))
            new_len = len(_dumps(new_msg))
            if new_len >= orig_len:
                continue
            if out_contents is None:
                out_contents = list(rewritten)
            out_contents[idx] = new_msg
            raw_chars += orig_len
            out_chars += new_len
        if out_contents is None:
            return rewritten, False, 0, 0
        return out_contents, True, raw_chars, out_chars

    def _apply_parts_tail_presend_and_dedup(
        self,
        rewritten: list[Any],
        part_start: int,
        *,
        protect_latest_response: bool = True,
    ) -> tuple[list[Any], bool, int, int]:
        """Forward-stable intra-message read-dedup & pre-send condensation for n < 3 payloads.

        Scans frozen/preceding parts read-only to seed seen-read anchors, and only rewrites
        parts at or after ``part_start`` inside the last message while optionally protecting
        the newest ``functionResponse``.
        """
        if (
            not rewritten
            or len(rewritten) >= 3
            or (
                self.presend_condense_min_chars <= 0
                and not self.tail_read_dedup
                and self.model_condense_min_chars <= 0
            )
        ):
            return rewritten, False, 0, 0

        condense_fn = self.condense_fn or _default_condense
        pending_by_id: dict[str, tuple[str, str, str, str]] = {}
        pending_by_name: dict[str, list[tuple[str, str, str]]] = {}
        pending_curated_by_id: dict[str, bool] = {}
        pending_curated_by_name: dict[str, list[bool]] = {}
        seen_full: dict[str, tuple[int, int]] = {}
        seen_rng: dict[tuple[str, str], tuple[int, int]] = {}
        seen_sha: dict[tuple[str, str], tuple[int, int]] = {}

        raw_chars = out_chars = 0
        last_msg_idx = len(rewritten) - 1
        last_msg = rewritten[last_msg_idx]
        if not isinstance(last_msg, dict) or not isinstance(last_msg.get("parts"), list):
            return rewritten, False, 0, 0

        last_parts = last_msg["parts"]
        latest_fr_idx = (
            next(
                (i for i in range(len(last_parts) - 1, -1, -1) if isinstance(last_parts[i], dict) and "functionResponse" in last_parts[i]),
                -1,
            )
            if protect_latest_response
            else -1
        )
        new_parts: list[Any] | None = None

        for msg_idx, msg in enumerate(rewritten):
            if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
                continue
            is_last_msg = msg_idx == last_msg_idx
            for part_idx, part in enumerate(msg["parts"]):
                if not isinstance(part, dict):
                    continue
                can_mutate = is_last_msg and part_idx >= part_start

                fc = part.get("functionCall")
                if isinstance(fc, dict):
                    fc_name = str(fc.get("name", ""))
                    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    if fc_name in _CURATED_CHECK_TOOL_NAMES:
                        is_curated = _is_curated_frostbyte_call(fc_name, args)
                        fc_id = fc.get("id")
                        if isinstance(fc_id, str) and fc_id:
                            pending_curated_by_id[fc_id] = is_curated
                        else:
                            pending_curated_by_name.setdefault(fc_name, []).append(is_curated)
                    if self.tail_read_dedup:
                        eff_name, eff_args = _resolve_mcp_tool(fc_name, args)
                        raw_path = _extract_path_from_args(eff_args)
                        norm_path = _norm_dedup_path(raw_path)
                        if eff_name in _WRITE_TOOL_NAMES and norm_path:
                            seen_full.pop(norm_path, None)
                            for k_rng in [k for k in seen_rng if k[0] == norm_path]:
                                seen_rng.pop(k_rng, None)
                            for k_sha in [k for k in seen_sha if k[0] == norm_path]:
                                seen_sha.pop(k_sha, None)
                        elif eff_name in _READ_TOOL_NAMES:
                            rng = _extract_read_range_from_args(eff_args)
                            fc_id = fc.get("id")
                            if isinstance(fc_id, str) and fc_id:
                                pending_by_id[fc_id] = (eff_name, norm_path, raw_path, rng)
                            else:
                                pending_by_name.setdefault(fc_name, []).append((norm_path, raw_path, rng))
                        elif fc_name == "call_mcp_tool" and not (isinstance(fc.get("id"), str) and fc.get("id")):
                            pending_by_name.setdefault(fc_name, []).append(None)
                    continue

                if (
                    can_mutate
                    and self.model_condense_min_chars > 0
                    and msg.get("role") == "model"
                    and part_idx < len(msg["parts"]) - 1
                    and not part.get("thought")
                    and "functionCall" not in part
                    and "functionResponse" not in part
                    and part.get("inlineData") is None
                    and part.get("fileData") is None
                    and isinstance(part.get("text"), str)
                ):
                    raw_text = part["text"]
                    if len(raw_text) >= self.model_condense_min_chars and MODEL_CONDENSE_MARKER not in raw_text[:80]:
                        ckey = model_reply_cache_key(raw_text, self.model_condense_budget)
                        wrapped = (
                            self.model_summary_store.get(ckey)
                            if self.model_summary_store is not None
                            else None
                        )
                        if wrapped is None:
                            wrapped = self._model_summary_cache.get(ckey)
                            if wrapped is not None:
                                self._model_summary_cache.move_to_end(ckey)
                        if wrapped is None:
                            body_text = ""
                            if self.model_condense_fn is not None:
                                try:
                                    body_text = (
                                        self.model_condense_fn(raw_text, self.model_condense_budget, "") or ""
                                    ).strip()
                                except Exception:
                                    body_text = ""
                            if (
                                not body_text
                                or len(body_text) >= int(len(raw_text) * 0.75)
                                or len(raw_text) - len(body_text) < 400
                            ):
                                body_text = condense_model_reply_deterministic(
                                    raw_text, budget=self.model_condense_budget
                                )
                            candidate_wrapped = wrap_condensed_model_reply(raw_text, body_text)
                            min_savings = max(300, self.model_condense_min_chars // 4)
                            if (
                                len(candidate_wrapped) < int(len(raw_text) * 0.80)
                                and len(raw_text) - len(candidate_wrapped) >= min_savings
                            ):
                                wrapped = candidate_wrapped
                                if self.model_summary_store is not None:
                                    self.model_summary_store.put(ckey, wrapped)
                                self._model_summary_cache[ckey] = wrapped
                                cache_cap = (
                                    max(2048, self.model_summary_store.max_entries)
                                    if self.model_summary_store is not None
                                    else 2048
                                )
                                if len(self._model_summary_cache) > cache_cap:
                                    self._model_summary_cache.popitem(last=False)
                        if wrapped is not None and len(wrapped) < len(raw_text):
                            raw_part_len = len(_dumps(part))
                            new_part = {
                                k: v
                                for k, v in part.items()
                                if k not in {"thoughtSignature", "thought_signature"}
                            }
                            new_part["text"] = wrapped
                            out_part_len = len(_dumps(new_part))
                            if new_parts is None:
                                new_parts = list(last_parts)
                            new_parts[part_idx] = new_part
                            raw_chars += raw_part_len
                            out_chars += out_part_len
                            continue

                if set(part) != {"functionResponse"}:
                    continue
                fr = part["functionResponse"]
                if not isinstance(fr, dict):
                    continue
                fr_name = str(fr.get("name", ""))

                fr_id = fr.get("id")
                is_mcp_read = fr_name == "call_mcp_tool" and (
                    (isinstance(fr_id, str) and fr_id in pending_by_id)
                    or bool(pending_by_name.get("call_mcp_tool"))
                )
                if self.tail_read_dedup and (fr_name in _READ_TOOL_NAMES or is_mcp_read):
                    norm_path = ""
                    raw_path = ""
                    rng = ":"
                    eff_fr_name = fr_name
                    if isinstance(fr_id, str) and fr_id and fr_id in pending_by_id:
                        eff_fr_name, norm_path, raw_path, rng = pending_by_id.pop(fr_id)
                    elif pending_by_name.get(fr_name):
                        item = pending_by_name[fr_name].pop(0)
                        if item is None:
                            is_mcp_read = False
                        else:
                            norm_path, raw_path, rng = item
                    if fr_name in _READ_TOOL_NAMES or is_mcp_read:
                        resp = fr.get("response")
                        fb_path, fb_rng = _extract_read_meta_from_response(resp)
                        if not raw_path and fb_path:
                            raw_path = fb_path
                            norm_path = _norm_dedup_path(raw_path)
                        if rng == ":" and fb_rng:
                            rng = fb_rng
                        raw_rendered = _dumps(part)
                        resp_rendered = resp if isinstance(resp, str) else _dumps(resp)
                        if len(resp_rendered) >= 400 and "[deduped" not in resp_rendered[:80]:
                            sha16 = hashlib.sha256(resp_rendered.encode("utf-8")).hexdigest()[:16]
                            prior_pos: tuple[int, int] | None = None
                            if norm_path:
                                prior_pos = next(
                                    (
                                        cand
                                        for cand in (
                                            seen_full.get(norm_path),
                                            seen_rng.get((norm_path, rng)),
                                            seen_sha.get((norm_path, sha16)),
                                        )
                                        if cand is not None
                                    ),
                                    None,
                                )
                            elif sha16:
                                prior_pos = seen_sha.get(("", sha16))
                            cur_pos = (msg_idx, part_idx)
                            if can_mutate and prior_pos is not None and prior_pos < cur_pos:
                                label = raw_path or eff_fr_name
                                if rng and rng != ":":
                                    label = f"{label}:{rng}"
                                prior_m, prior_p = prior_pos
                                stub = f"[deduped: {label} identical to verbatim read at msg #{prior_m + 1} part #{prior_p + 1}]"
                                new_part = {"functionResponse": {**fr, "response": {"output": stub}}}
                                out_len = len(_dumps(new_part))
                                if len(raw_rendered) - out_len >= 200:
                                    if new_parts is None:
                                        new_parts = list(last_parts)
                                    new_parts[part_idx] = new_part
                                    raw_chars += len(raw_rendered)
                                    out_chars += out_len
                                    continue
                            if norm_path:
                                if rng == ":":
                                    seen_full.setdefault(norm_path, cur_pos)
                                seen_rng.setdefault((norm_path, rng), cur_pos)
                                seen_sha.setdefault((norm_path, sha16), cur_pos)
                            else:
                                seen_sha.setdefault(("", sha16), cur_pos)
                        continue

                is_curated_cmd = False
                if fr_name in _CURATED_CHECK_TOOL_NAMES:
                    fr_id = fr.get("id")
                    if isinstance(fr_id, str) and fr_id and fr_id in pending_curated_by_id:
                        is_curated_cmd = pending_curated_by_id.pop(fr_id)
                    elif pending_curated_by_name.get(fr_name):
                        is_curated_cmd = pending_curated_by_name[fr_name].pop(0)
                if (
                    not can_mutate
                    or is_curated_cmd
                    or (protect_latest_response and part_idx == latest_fr_idx)
                    or self.presend_condense_min_chars <= 0
                    or fr_name not in _PRESEND_CONDENSE_TOOL_NAMES
                ):
                    continue
                raw_rendered = _dumps(part)
                if len(raw_rendered) < self.presend_condense_min_chars:
                    continue
                cache_key = hashlib.sha256(b"presend:" + raw_rendered.encode("utf-8")).digest()
                cached = self._tail_response_cache.get(cache_key)
                if cached is None:
                    new_part = _summarize_part(
                        part,
                        text_threshold=self.text_threshold,
                        response_budget=max(self.response_budget, 600),
                        condense_fn=condense_fn,
                        call_arg_budget=self.call_arg_budget,
                        call_arg_tier=self.call_arg_tier,
                    )
                    if new_part == part:
                        continue
                    out_len = len(_dumps(new_part))
                    raw_len = len(raw_rendered)
                    if raw_len - out_len < max(self.presend_condense_min_chars // 2, raw_len // 2):
                        continue
                    cached = (new_part, raw_len, out_len)
                    self._tail_response_cache[cache_key] = cached
                    if len(self._tail_response_cache) > 128:
                        self._tail_response_cache.popitem(last=False)
                else:
                    self._tail_response_cache.move_to_end(cache_key)
                new_part, raw_len, out_len = cached
                if new_parts is None:
                    new_parts = list(last_parts)
                new_parts[part_idx] = new_part
                raw_chars += raw_len
                out_chars += out_len

        if new_parts is None:
            return rewritten, False, 0, 0
        out_contents = list(rewritten)
        out_contents[last_msg_idx] = {**last_msg, "parts": new_parts}
        return out_contents, True, raw_chars, out_chars

    def _apply_intra_message_compaction(
        self,
        contents: list[Any],
        *,
        model: str,
        context_config_hash: str,
        compact_min_messages: int,
        compact_min_chars: int,
        compact_summary_budget: int,
        compact_keep_recent_turns: int = DEFAULT_COMPACT_KEEP_RECENT_TURNS,
        drop_old_thoughts: bool | None = None,
    ) -> dict[str, Any] | None:
        """Compact oversized single/two-message subagent loops via balanced part epochs."""
        if self.compact_store is None or not (0 < len(contents) < 3):
            return None
        last_msg = contents[-1]
        if not isinstance(last_msg, dict) or not isinstance(last_msg.get("parts"), list):
            return None
        parts = last_msg["parts"]
        tail_parts = DEFAULT_TAIL_PARTS if compact_keep_recent_turns > 0 else 6
        cutoff = _find_safe_parts_compact_cutoff(parts, tail_parts)
        if cutoff < 2:
            return None

        head0_sig = (
            hashlib.sha256(_dumps(contents[0]).encode("utf-8")).hexdigest()[:16]
            if len(contents) == 2
            else ""
        )
        seed = f"parts_compact:{len(contents)}:{head0_sig}:".encode("utf-8")
        p_hashes = prefix_hashes(parts, seed=seed)
        model_tag = f"{model}:intra:{len(contents)}"
        best = self._find_best_compact_epoch(p_hashes, len(parts), model_tag, context_config_hash)
        prev_k = int(best["len"]) if best is not None else 0

        min_parts = max(tail_parts + 4, min(compact_min_messages, 24))
        min_span = max(compact_summary_budget * 3 // 2, min(compact_min_chars, 60_000))

        head_msgs: list[Any] = []
        if len(contents) == 2:
            head_msgs = [contents[0]]

        if best is not None:
            delta_parts = parts[prev_k:cutoff]
            delta_chars = sum(len(_dumps(p)) for p in delta_parts)
            should_extend = cutoff > prev_k and (
                (cutoff - prev_k >= min_parts and delta_chars >= min_span)
                or delta_chars >= compact_min_chars
            )
            if not should_extend:
                compact_parts = list(best["messages"])
                tail_slice = list(parts[prev_k:])
                out_last = {**last_msg, "parts": compact_parts + tail_slice}
                out_contents = head_msgs + [out_last]
                out_contents, pre_rewritten, pre_raw, pre_out = self._apply_parts_tail_presend_and_dedup(
                    out_contents,
                    part_start=len(compact_parts),
                    protect_latest_response=True,
                )
                saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
                res: dict[str, Any] = {
                    "contents": out_contents,
                    "messages": len(contents),
                    "boundary": prev_k,
                    "parts_tail_start": len(compact_parts),
                    "extended": False,
                    "fresh": False,
                    "raw_chars": 0,
                    "out_chars": 0,
                    "prefix_saved_chars": saved,
                    "compacted": True,
                    "compact_hit": True,
                    "compact_extended": False,
                    "compact_boundary": prev_k,
                    "compact_raw_chars": 0,
                    "compact_out_chars": 0,
                    "compact_prefix_saved_chars": saved,
                    "compact_intra_message": True,
                }
                if pre_rewritten:
                    res["tail_rewritten"] = True
                    res["tail_raw_chars"] = pre_raw
                    res["tail_out_chars"] = pre_out
                return res

        segment_parts = parts[prev_k:cutoff]
        span_chars = sum(len(_dumps(p)) for p in segment_parts)
        if best is None:
            if not ((len(parts) >= min_parts and span_chars >= min_span) or span_chars >= compact_min_chars):
                return None

        prior_summary: str | None = None
        if best is not None and isinstance(best.get("messages"), list) and best["messages"]:
            p0 = best["messages"][0]
            if isinstance(p0, dict) and isinstance(p0.get("text"), str):
                prior_summary = p0["text"]

        seg_msgs = [{"role": last_msg.get("role", "user"), "parts": segment_parts}]
        compact_pair, _ = build_compaction_pair(
            seg_msgs,
            budget=compact_summary_budget,
            single_user_message=True,
            prior_summary=prior_summary,
            raw_segment=seg_msgs,
        )

        compact_part = compact_pair[0]["parts"][0]
        out_c = len(_dumps(compact_part))
        if out_c >= span_chars and best is None:
            return None

        epoch_key = _epoch_cache_key(p_hashes[cutoff - 1], model_tag)
        total_raw = (int(best.get("raw_chars", 0)) if best is not None else 0) + span_chars
        self.compact_store.put(epoch_key, cutoff, [compact_part], raw_chars=total_raw, out_chars=out_c)

        out_last = {**last_msg, "parts": [compact_part] + list(parts[cutoff:])}
        out_contents = head_msgs + [out_last]
        out_contents, pre_rewritten, pre_raw, pre_out = self._apply_parts_tail_presend_and_dedup(
            out_contents,
            part_start=1,
            protect_latest_response=True,
        )
        res = {
            "contents": out_contents,
            "messages": len(contents),
            "boundary": cutoff,
            "parts_tail_start": 1,
            "extended": best is not None,
            "fresh": best is None,
            "raw_chars": 0,
            "out_chars": 0,
            "prefix_saved_chars": 0,
            "compacted": True,
            "compact_hit": False,
            "compact_extended": best is not None,
            "compact_boundary": cutoff,
            "compact_raw_chars": span_chars,
            "compact_out_chars": out_c,
            "compact_prefix_saved_chars": 0,
            "compact_mode_used": "deterministic",
            "compact_intra_message": True,
        }
        if pre_rewritten:
            res["tail_rewritten"] = True
            res["tail_raw_chars"] = pre_raw
            res["tail_out_chars"] = pre_out
        return res

    def _find_best_compact_epoch(
        self,
        hashes: list[str],
        n: int,
        model: str,
        context_config_hash: str,
    ) -> dict | None:
        if self.compact_store is None:
            return None
        for entry in self.compact_store.entries():
            k = int(entry.get("len", 0))
            if not (0 < k < n):
                continue
            h = entry.get("hash")
            if h == _epoch_cache_key(hashes[k - 1], model) or (
                context_config_hash and h == _legacy_epoch_cache_key(hashes[k - 1], model, context_config_hash)
            ):
                if isinstance(h, str):
                    self.compact_store.touch(h)
                return entry
        return None

    def _apply_suffix_prefix(
        self,
        pair: list[Any],
        suffix: list[Any],
        *,
        epoch_key: str,
        compact_min_chars: int,
        drop_old_thoughts: bool | None = None,
        base_prefix_chars: int = 0,
    ) -> tuple[list[Any], dict[str, Any]]:
        """Apply frozen prefix summarization to post-compaction suffix messages.

        Prevents unbounded token growth during long tool loops or kept recent turns
        while preserving prefix cache stability via epoch-seeded suffix hashes.
        """
        empty = {
            "boundary": 0,
            "fresh": False,
            "extended": False,
            "raw_chars": 0,
            "out_chars": 0,
            "saved": 0,
        }
        if not suffix:
            return list(pair), empty

        suffix_hashes = (
            prefix_hashes(suffix, seed=f"suffix:{epoch_key}:".encode("utf-8"))
            if len(suffix) >= 3
            else None
        )
        has_frozen_suffix = (
            suffix_hashes is not None and self._find_best(suffix_hashes, len(suffix)) is not None
        )
        eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
        eff_tail = min(self.tail_keep, max(2, len(suffix) // 3)) if len(suffix) < self.min_messages else self.tail_keep
        candidate_suffix = suffix[:max(0, len(suffix) - eff_tail)]
        if compact_min_chars <= 200_000:
            base_defer = max(self.extend_min_chars, compact_min_chars)
            suffix_defer_chars = (
                min(self.extend_force_chars, base_defer)
                if self.extend_force_chars > 0
                else base_defer
            )
        elif compact_min_chars <= 360_000:
            suffix_defer_chars = max(self.extend_min_chars, compact_min_chars)
        else:
            base_defer = max(
                self.extend_min_chars,
                min(compact_min_chars, 280_000) // 5,
            )
            suffix_defer_chars = (
                min(self.extend_force_chars, base_defer)
                if self.extend_force_chars > 0
                else base_defer
            )
        if not has_frozen_suffix and _rewritable_chars(candidate_suffix, drop_old_thoughts=eff_drop) < suffix_defer_chars:
            return list(pair) + list(suffix), empty

        pair_chars = sum(len(_dumps(m)) for m in pair)
        sres = self._apply_prefix(
            suffix,
            hashes=suffix_hashes,
            drop_old_thoughts=drop_old_thoughts,
            base_prefix_chars=base_prefix_chars + pair_chars,
        )
        if sres.get("skipped"):
            return list(pair) + list(suffix), empty

        s_fresh = bool(sres.get("fresh", False))
        s_extended = bool(sres.get("extended", False))
        s_raw = int(sres.get("raw_chars", 0))
        s_out = int(sres.get("out_chars", 0))
        s_saved = (
            max(0, s_raw - s_out)
            if (s_fresh or s_extended)
            else int(sres.get("prefix_saved_chars", 0))
        )
        return list(pair) + list(sres["contents"]), {
            "boundary": int(sres.get("boundary", 0)),
            "fresh": s_fresh,
            "extended": s_extended,
            "raw_chars": s_raw,
            "out_chars": s_out,
            "saved": s_saved,
        }

    def _apply_epoch_compaction(
        self,
        contents: list[Any],
        *,
        model: str,
        context_config_hash: str,
        compact_min_messages: int,
        compact_min_chars: int,
        compact_summary_budget: int,
        compact_keep_recent_turns: int = DEFAULT_COMPACT_KEEP_RECENT_TURNS,
        hashes: list[str] | None = None,
        drop_old_thoughts: bool | None = None,
        base_prefix_chars: int = 0,
    ) -> dict[str, Any] | None:
        if self.compact_store is None or len(contents) < 3:
            return None
        n = len(contents)
        if hashes is None:
            hashes = prefix_hashes(contents)
        best = self._find_best_compact_epoch(hashes, n, model, context_config_hash)
        prev_k = int(best["len"]) if best is not None else 0
        best_prefix = self._find_best(hashes, n) if best is None else None
        best_suffix: dict[str, Any] | None = None
        if best is not None and prev_k < n:
            prev_epoch_key = str(best.get("hash") or _epoch_cache_key(hashes[prev_k - 1], model, context_config_hash))
            suffix_seed = f"suffix:{prev_epoch_key}:".encode("utf-8")
            suffix_hashes = prefix_hashes(contents[prev_k:], seed=suffix_seed)
            best_suffix = self._find_best(suffix_hashes, n - prev_k)

        def _span_wire_chars(start: int, end: int) -> int:
            if end <= start:
                return 0
            if best is not None and best_suffix is not None and start >= prev_k:
                sk = int(best_suffix["len"])
                frozen_end = prev_k + sk
                frozen_msgs = best_suffix.get("messages") or ()
                if end <= frozen_end:
                    return sum(len(_dumps(m)) for m in frozen_msgs[start - prev_k : end - prev_k])
                if start < frozen_end:
                    return sum(len(_dumps(m)) for m in frozen_msgs[start - prev_k :]) + sum(
                        len(_dumps(m)) for m in contents[frozen_end:end]
                    )
            elif best is None and best_prefix is not None:
                fk = int(best_prefix["len"])
                frozen_msgs = best_prefix.get("messages") or ()
                if end <= fk:
                    return sum(len(_dumps(m)) for m in frozen_msgs[start:end])
                if start < fk:
                    return sum(len(_dumps(m)) for m in frozen_msgs[start:]) + sum(
                        len(_dumps(m)) for m in contents[fk:end]
                    )
            return sum(len(_dumps(m)) for m in contents[start:end])

        min_meaningful_delta = max(compact_summary_budget * 3 // 2, 8_000)
        runaway_chars = max(compact_min_chars * 2, 320_000)

        def _compact_gate(delta_msgs: int, span_chars: int, *, min_meaningful: int = min_meaningful_delta) -> bool:
            return span_chars >= min_meaningful and (
                (delta_msgs >= compact_min_messages and span_chars >= compact_min_chars)
                or span_chars >= runaway_chars
            )

        target = _find_compaction_target(contents, compact_keep_recent_turns)
        if target == 0 and not is_fresh_user_text_turn(contents[-1]):
            last_user_idx = prev_k
            for u_idx in range(n - 1, prev_k - 1, -1):
                if is_fresh_user_text_turn(contents[u_idx]):
                    last_user_idx = u_idx
                    break
            active_len = n - last_user_idx
            if (compact_keep_recent_turns == 0 and best is not None) or active_len >= 12:
                valid_boundaries = [
                    idx
                    for idx in range(n - 2, prev_k, -1)
                    if is_fresh_user_text_turn(contents[idx]) and is_complete_compaction_boundary(contents[: idx + 1])
                ]
                if valid_boundaries:
                    cands = (
                        [valid_boundaries[0]]
                        if compact_keep_recent_turns <= 0
                        else list(reversed(valid_boundaries[: min(len(valid_boundaries), compact_keep_recent_turns)]))
                    )
                    for cand in cands:
                        seg_chars = _span_wire_chars(prev_k, cand)
                        if _compact_gate(cand - prev_k, seg_chars):
                            target = cand
                            break
            if target == 0:
                min_meaningful_mid = max(compact_summary_budget * 2, min(60_000, compact_min_chars))
                keep_tail = (
                    max(4, min(8, (n - prev_k) // 4))
                    if compact_keep_recent_turns <= 0
                    else max(8, min(14, compact_keep_recent_turns * 4))
                )
                if active_len >= 12 and (n - prev_k) >= max(12, keep_tail + 4):
                    for idx in range(n - keep_tail, prev_k + 3, -1):
                        m_at = contents[idx]
                        m_prev = contents[idx - 1]
                        if (
                            isinstance(m_at, dict)
                            and m_at.get("role") == "model"
                            and not _has_function_response(m_at)
                            and isinstance(m_prev, dict)
                            and (m_prev.get("role") == "user" or _has_function_response(m_prev))
                            and _all_tool_calls_balanced(contents[:idx])
                        ):
                            seg_chars = _span_wire_chars(prev_k, idx)
                            if _compact_gate(idx - prev_k, seg_chars, min_meaningful=min_meaningful_mid):
                                target = idx
                                break
        if target > 0:
            should_compact = False
            if best is None:
                delta_chars = _span_wire_chars(0, target)
                if _compact_gate(target, delta_chars):
                    should_compact = True
            else:
                if target > prev_k:
                    delta_chars = _span_wire_chars(prev_k, target)
                    if _compact_gate(target - prev_k, delta_chars):
                        should_compact = True

            if should_compact:
                single_user = isinstance(contents[target], dict) and contents[target].get("role") == "model"
                prior_summary = _extract_compact_body(list(best["messages"])) if best is not None else ""
                delta_start = int(best["len"]) if (best is not None and prior_summary) else 0
                segment = contents[delta_start:target]
                raw_segment = contents[:target]
                pair, cstats = build_compaction_pair(
                    segment,
                    budget=compact_summary_budget,
                    single_user_message=single_user,
                    prior_summary=prior_summary or None,
                    raw_segment=raw_segment,
                )
                raw_total = int(cstats["raw_chars"])
                out_pair = int(cstats["out_chars"])
                prev_raw = int(best.get("raw_chars", 0)) if best is not None else 0
                prev_out = int(best.get("out_chars", 0)) if best is not None else 0
                raw_delta = max(0, raw_total - prev_raw) if best is not None else raw_total
                out_delta = max(0, out_pair - prev_out) if best is not None else out_pair
                epoch_key = _epoch_cache_key(hashes[target - 1], model, context_config_hash)
                self.compact_store.put(epoch_key, target, pair, raw_chars=raw_total, out_chars=out_pair)
                out_contents, sres = self._apply_suffix_prefix(
                    pair,
                    list(contents[target:]),
                    epoch_key=epoch_key,
                    compact_min_chars=compact_min_chars,
                    drop_old_thoughts=drop_old_thoughts,
                    base_prefix_chars=base_prefix_chars,
                )
                tail_start = len(pair) + int(sres["boundary"])
                tail_out, tail_rewritten, tail_raw, tail_out_chars = self._apply_tail_eager_responses(
                    out_contents, start=tail_start
                )
                tail_out, pre_rewritten, pre_raw, pre_out = self._apply_tail_presend_and_dedup(
                    tail_out, start=tail_start
                )
                eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
                th_rewritten, th_raw, th_out = False, 0, 0
                if eff_drop:
                    tail_out, th_rewritten, th_raw, th_out = self._apply_tail_drop_old_thoughts(
                        tail_out, start=tail_start
                    )
                tail_rewritten = tail_rewritten or pre_rewritten or th_rewritten
                tail_raw += pre_raw + th_raw
                tail_out_chars += pre_out + th_out
                th_saved = max(0, th_raw - th_out)
                return {
                    "contents": tail_out,
                    "messages": n,
                    "boundary": target + int(sres["boundary"]),
                    "compact_boundary": target,
                    "compact_delta_start": delta_start,
                    "compact_prior_summary": prior_summary,
                    "compact_epoch_key": epoch_key,
                    "compact_pair_len": len(pair),
                    "compacted": True,
                    "compact_fresh": best is None,
                    "compact_extended": best is not None,
                    "compact_raw_chars": raw_total,
                    "compact_out_chars": out_pair,
                    "compact_prev_out": prev_out,
                    "suffix_out_chars": int(sres["out_chars"]),
                    "suffix_saved_chars": int(sres["saved"]),
                    "fresh": best is None,
                    "extended": best is not None,
                    "raw_chars": raw_delta + int(sres["raw_chars"]),
                    "out_chars": out_delta + int(sres["out_chars"]),
                    "prefix_saved_chars": max(0, raw_total - out_pair) + int(sres["saved"]),
                    "tail_rewritten": tail_rewritten,
                    "tail_raw_chars": tail_raw,
                    "tail_out_chars": tail_out_chars,
                    "thoughts_dropped": th_rewritten,
                    "thoughts_dropped_chars": th_saved,
                }

        if best is None:
            return None

        k = int(best["len"])
        pair = list(best["messages"])
        if k < n and isinstance(contents[k], dict) and contents[k].get("role") == "model" and len(pair) > 1:
            pair = pair[:1]
        epoch_key = str(best.get("hash") or _epoch_cache_key(hashes[k - 1], model, context_config_hash))
        out_contents, sres = self._apply_suffix_prefix(
            pair,
            list(contents[k:]),
            epoch_key=epoch_key,
            compact_min_chars=compact_min_chars,
            drop_old_thoughts=drop_old_thoughts,
            base_prefix_chars=base_prefix_chars,
        )
        tail_start = len(pair) + int(sres["boundary"])
        tail_out, tail_rewritten, tail_raw, tail_out_chars = self._apply_tail_eager_responses(
            out_contents, start=tail_start
        )
        tail_out, pre_rewritten, pre_raw, pre_out = self._apply_tail_presend_and_dedup(
            tail_out, start=tail_start
        )
        eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
        th_rewritten, th_raw, th_out = False, 0, 0
        if eff_drop:
            tail_out, th_rewritten, th_raw, th_out = self._apply_tail_drop_old_thoughts(
                tail_out, start=tail_start
            )
        tail_rewritten = tail_rewritten or pre_rewritten or th_rewritten
        tail_raw += pre_raw + th_raw
        tail_out_chars += pre_out + th_out
        saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
        res: dict[str, Any] = {
            "contents": tail_out,
            "messages": n,
            "boundary": k + int(sres["boundary"]),
            "compact_boundary": k,
            "compacted": True,
            "compact_fresh": False,
            "compact_extended": False,
            "compact_raw_chars": 0,
            "compact_out_chars": 0,
            "fresh": bool(sres["fresh"]),
            "extended": bool(sres["extended"]),
            "raw_chars": int(sres["raw_chars"]),
            "out_chars": int(sres["out_chars"]),
            "prefix_saved_chars": saved + int(sres["saved"]),
        }
        if tail_rewritten:
            res["tail_rewritten"] = True
            res["tail_raw_chars"] = tail_raw
            res["tail_out_chars"] = tail_out_chars
        if th_rewritten:
            res["thoughts_dropped"] = True
            res["thoughts_dropped_chars"] = max(0, th_raw - th_out)
        return res

    def apply(
        self,
        contents: list[Any],
        *,
        auto_compact: bool = False,
        model: str = "",
        context_config_hash: str = "",
        compact_min_messages: int = DEFAULT_COMPACT_MIN_MESSAGES,
        compact_min_chars: int = DEFAULT_COMPACT_MIN_CHARS,
        compact_summary_budget: int = DEFAULT_COMPACT_SUMMARY_BUDGET,
        compact_keep_recent_turns: int = DEFAULT_COMPACT_KEEP_RECENT_TURNS,
        drop_old_thoughts: bool | None = None,
        base_prefix_chars: int = 0,
        idle_seconds: float | None = None,
        idle_compact_ttl_sec: float = 0.0,
        idle_compact_min_chars: int = 80_000,
        idle_compact_min_messages: int = 16,
    ) -> dict[str, Any]:
        """Rewrite the frozen prefix and newly visible noisy tool responses."""
        defer_prefix = False
        shared_hashes: list[str] | None = None
        idle_triggered = (
            idle_seconds is not None
            and idle_compact_ttl_sec > 0
            and idle_seconds >= idle_compact_ttl_sec
        )
        eff_compact_min_chars = (
            min(compact_min_chars, max(20_000, int(idle_compact_min_chars)))
            if idle_triggered
            else compact_min_chars
        )
        eff_compact_min_messages = (
            min(compact_min_messages, max(4, int(idle_compact_min_messages)))
            if idle_triggered
            else compact_min_messages
        )
        if auto_compact:
            if self.compact_store is not None and 0 < len(contents) < 3:
                intra_res = self._apply_intra_message_compaction(
                    contents,
                    model=model,
                    context_config_hash=context_config_hash,
                    compact_min_messages=eff_compact_min_messages,
                    compact_min_chars=eff_compact_min_chars,
                    compact_summary_budget=compact_summary_budget,
                    compact_keep_recent_turns=compact_keep_recent_turns,
                    drop_old_thoughts=drop_old_thoughts,
                )
                if intra_res is not None:
                    intra_res["idle_compacted"] = bool(idle_triggered)
                    return intra_res
            if self.compact_store is not None and len(contents) >= 3:
                shared_hashes = prefix_hashes(contents)
            compacted_res = self._apply_epoch_compaction(
                contents,
                model=model,
                context_config_hash=context_config_hash,
                compact_min_messages=eff_compact_min_messages,
                compact_min_chars=eff_compact_min_chars,
                compact_summary_budget=compact_summary_budget,
                compact_keep_recent_turns=compact_keep_recent_turns,
                hashes=shared_hashes,
                drop_old_thoughts=drop_old_thoughts,
                base_prefix_chars=base_prefix_chars,
            )
            if compacted_res is not None:
                compacted_res["idle_compacted"] = bool(idle_triggered)
                return compacted_res
            eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
            prefix_defer_chars = (
                compact_min_chars * 2
                if compact_min_chars <= 360_000
                else min(compact_min_chars * 2, 320_000)
            )
            best_prefix = (
                self._find_best(shared_hashes, len(contents))
                if shared_hashes is not None
                else None
            )
            has_frozen = best_prefix is not None and int(best_prefix.get("len", 0)) >= 3
            # Give active tool loops 2x headroom above compact_min_chars (capped at
            # 320k) before falling back to partial _apply_prefix (including n < 3 turns
            # so a small early turn doesn't freeze a 1-msg entry and defeat defer_prefix).
            if not has_frozen and _rewritable_chars(contents, drop_old_thoughts=eff_drop) < prefix_defer_chars:
                defer_prefix = True

        if defer_prefix:
            result = {
                "contents": contents,
                "messages": len(contents),
                "boundary": 0,
                "extended": False,
                "fresh": False,
                "raw_chars": 0,
                "out_chars": 0,
                "prefix_saved_chars": 0,
                "skipped": True,
            }
        else:
            result = self._apply_prefix(
                contents,
                hashes=shared_hashes,
                drop_old_thoughts=drop_old_thoughts,
                base_prefix_chars=base_prefix_chars,
            )
        result.setdefault("compacted", False)
        result.setdefault("compact_boundary", 0)
        result.setdefault("compact_raw_chars", 0)
        result.setdefault("compact_out_chars", 0)
        if len(contents) < 3:
            # Old persisted part-level entries may already have condensed the
            # newest result. Restore it without mutating the frozen entry.
            if contents and isinstance(contents[-1], dict):
                raw_parts = contents[-1].get("parts")
                out_msg = result["contents"][-1]
                out_parts = out_msg.get("parts") if isinstance(out_msg, dict) else None
                if isinstance(raw_parts, list) and isinstance(out_parts, list):
                    response_idx = next(
                        (i for i in range(len(raw_parts) - 1, -1, -1)
                         if isinstance(raw_parts[i], dict) and "functionResponse" in raw_parts[i]),
                        None,
                    )
                    if response_idx is not None and response_idx < len(out_parts):
                        if out_parts[response_idx] != raw_parts[response_idx]:
                            new_parts = list(out_parts)
                            new_parts[response_idx] = raw_parts[response_idx]
                            out_contents = list(result["contents"])
                            out_contents[-1] = {**out_msg, "parts": new_parts}
                            result["contents"] = out_contents
                            result["legacy_latest_restored"] = True
                            result["raw_chars"] = 0
                            result["out_chars"] = 0
                            result["prefix_saved_chars"] = 0
            part_start = int(result.get("parts_tail_start", 0))
            if part_start == 0 and int(result.get("boundary", 0)) > 0 and contents and isinstance(contents[-1], dict):
                raw_len = len(contents[-1].get("parts") or [])
                out_len = len((result["contents"][-1] or {}).get("parts") or []) if isinstance(result["contents"][-1], dict) else 0
                b = int(result["boundary"])
                if b >= raw_len:
                    part_start = out_len
                else:
                    part_start = max(0, out_len - (raw_len - b))
            out_contents, pre_rewritten, pre_raw, pre_out = self._apply_parts_tail_presend_and_dedup(
                result["contents"],
                part_start=part_start,
                protect_latest_response=True,
            )
            if pre_rewritten:
                result["contents"] = out_contents
                result["tail_rewritten"] = True
                result["tail_raw_chars"] = int(result.get("tail_raw_chars", 0)) + pre_raw
                result["tail_out_chars"] = int(result.get("tail_out_chars", 0)) + pre_out
                result.pop("skipped", None)
            return result

        start = max(0, min(len(contents), int(result["boundary"])))
        rewritten = result["contents"]
        out_contents, tail_rewritten, raw_chars, out_chars = self._apply_tail_eager_responses(rewritten, start)
        out_contents, pre_rewritten, pre_raw, pre_out = self._apply_tail_presend_and_dedup(out_contents, start)
        eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
        th_rewritten, th_raw, th_out = False, 0, 0
        if eff_drop:
            out_contents, th_rewritten, th_raw, th_out = self._apply_tail_drop_old_thoughts(out_contents, start)
        if tail_rewritten or pre_rewritten or th_rewritten:
            result["contents"] = out_contents
            result["tail_rewritten"] = True
            result["tail_raw_chars"] = raw_chars + pre_raw + th_raw
            result["tail_out_chars"] = out_chars + pre_out + th_out
            if th_rewritten:
                result["thoughts_dropped"] = True
                result["thoughts_dropped_chars"] = max(0, th_raw - th_out)
            result.pop("skipped", None)
        return result

    def _apply_prefix(
        self,
        contents: list[Any],
        *,
        hashes: list[str] | None = None,
        drop_old_thoughts: bool | None = None,
        base_prefix_chars: int = 0,
    ) -> dict[str, Any]:
        """Rewrite history; return {'contents': [...], stats...}.

        The rewritten prefix is byte-stable across calls as the history grows,
        and also triggers dynamically when payload size exceeds ``min_chars``
        even if ``len(contents) < min_messages``.
        """
        n = len(contents)
        stats: dict[str, Any] = {
            "messages": n,
            "boundary": 0,
            "extended": False,
            "fresh": False,
            "raw_chars": 0,
            "out_chars": 0,
            "prefix_saved_chars": 0,
        }
        if n == 0:
            stats["skipped"] = True
            return {"contents": contents, **stats}

        eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
        size_triggered = False
        total_chars = 0
        if n < self.min_messages:
            total_chars = _rewritable_chars(contents, drop_old_thoughts=eff_drop)
            if total_chars < self.min_chars:
                stats["skipped"] = True
                return {"contents": contents, **stats}
            size_triggered = True

        # Frozen parts-level condensation when there are very few messages (n=1 or n=2)
        if size_triggered and n < 3:
            if n == 1:
                new_msg, pstats = self._apply_parts_frozen(
                    contents[0], protect_latest_response=True, drop_old_thoughts=drop_old_thoughts
                )
                out_contents = [new_msg]
                if not pstats["fresh"] and not pstats["extended"] and pstats["boundary"] == 0:
                    stats["skipped"] = True
                    return {"contents": contents, **stats}
                stats.update(pstats)
                return {"contents": out_contents, **stats}

            # n == 2: freeze message 0 via message-level hash + freeze message 1 parts prefix
            m0_hashes = prefix_hashes(contents[:1])
            best0 = self._find_best(m0_hashes, 1)
            raw0 = out0 = 0
            saved0 = 0
            fresh0 = False
            if best0 is None:
                head0, raw0, out0 = self._rewrite(contents[:1], drop_old_thoughts=drop_old_thoughts)
                self.store.put(m0_hashes[0], 1, head0, raw_chars=raw0, out_chars=out0)
                fresh0 = True
            else:
                head0 = best0["messages"]
                saved0 = max(0, int(best0.get("raw_chars", 0)) - int(best0.get("out_chars", 0)))

            new_m1, pstats = self._apply_parts_frozen(
                contents[1], protect_latest_response=True, drop_old_thoughts=drop_old_thoughts
            )
            stats.update(
                boundary=max(1, int(pstats["boundary"])),
                fresh=fresh0 or pstats["fresh"],
                extended=pstats["extended"],
                raw_chars=raw0 + pstats["raw_chars"],
                out_chars=out0 + pstats["out_chars"],
                prefix_saved_chars=saved0 + pstats["prefix_saved_chars"],
            )
            return {"contents": head0 + [new_m1], **stats}

        if hashes is None:
            hashes = prefix_hashes(contents)
        effective_tail = min(self.tail_keep, max(2, n // 3)) if size_triggered else self.tail_keep
        target = max(0, n - effective_tail)
        if target == 0:
            stats["skipped"] = True
            return {"contents": contents, **stats}

        # Longest stored rewrite whose key equals the chain hash of this
        # history's prefix of the same length (content-anchored match).
        best = self._find_best(hashes, n)

        if best is None:
            rewritten, raw, out = self._rewrite(contents[:target], drop_old_thoughts=drop_old_thoughts)
            saved = raw - out
            required_fresh = self.min_rewrite_savings_chars
            if base_prefix_chars > 0 and self.min_rewrite_savings_chars > 0:
                tail_chars = sum(len(_dumps(m)) for m in contents[target:])
                bust_out_chars = base_prefix_chars + out + tail_chars
                required_fresh = max(required_fresh, int(bust_out_chars * 0.75))
            if saved <= 0 or (required_fresh > 0 and saved < required_fresh):
                stats["skipped"] = True
                return {"contents": contents, **stats}
            self.store.put(hashes[target - 1], target, rewritten, raw_chars=raw, out_chars=out)
            stats.update(boundary=target, fresh=True, raw_chars=raw, out_chars=out)
            return {"contents": rewritten + contents[target:], **stats}

        k = best["len"]
        if k >= target:
            saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
            stats.update(boundary=k, raw_chars=0, out_chars=0, prefix_saved_chars=saved)
            return {"contents": best["messages"] + contents[k:], **stats}

        delta_rewritable = (
            _rewritable_chars(contents[k:target], drop_old_thoughts=eff_drop)
            if (self.extend_min_chars > 0 or self.extend_force_chars > 0)
            else 0
        )
        force_by_size = (
            self.extend_force_chars > 0
            and self.extend_min_chars > 0
            and delta_rewritable >= self.extend_force_chars
        )
        if not force_by_size and (
            (target - k < self.extend_min)
            or (self.extend_min_chars > 0 and delta_rewritable < self.extend_min_chars)
        ):
            # Below extend thresholds: keep frozen boundary (cache stays hot).
            saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
            stats.update(boundary=k, raw_chars=0, out_chars=0, prefix_saved_chars=saved)
            return {"contents": best["messages"] + contents[k:], **stats}

        # Boundary advances only when both message count/char delta and cache-break-even savings clear thresholds.
        seg, raw, out = self._rewrite(contents[k:target], msg_offset=k, drop_old_thoughts=drop_old_thoughts)
        seg_saved = raw - out
        prev_out = int(best.get("out_chars", 0))
        # Gemini invalidates the entire contents cache on any prefix mutation (down to sys+tools),
        # so extending an already-frozen prefix must clear both prev_out (+ base_prefix_chars)
        # and 75% of the full uncached re-send cost (base_prefix_chars + prev_out + out + tail).
        tail_chars_ext = sum(len(_dumps(m)) for m in contents[target:]) if self.min_rewrite_savings_chars > 0 else 0
        required_savings = (
            max(
                self.min_rewrite_savings_chars,
                base_prefix_chars + prev_out,
                int((base_prefix_chars + prev_out + out + tail_chars_ext) * 0.75),
            )
            if self.min_rewrite_savings_chars > 0
            else 0
        )
        if seg_saved <= 0 or (required_savings > 0 and seg_saved < required_savings):
            prev_saved = max(0, int(best.get("raw_chars", 0)) - prev_out)
            stats.update(boundary=k, raw_chars=0, out_chars=0, prefix_saved_chars=prev_saved)
            return {"contents": best["messages"] + contents[k:], **stats}
        combined = best["messages"] + seg
        total_raw = int(best.get("raw_chars", 0)) + raw
        total_out = int(best.get("out_chars", 0)) + out
        self.store.put(hashes[target - 1], target, combined, raw_chars=total_raw, out_chars=total_out)
        stats.update(boundary=target, extended=True, raw_chars=raw, out_chars=out)
        return {"contents": combined + contents[target:], **stats}


def measure_reread_rate(contents: list[Any]) -> dict[str, Any]:
    """Measure how often read tools re-read files previously written/edited in history."""
    written: set[str] = set()
    reread_paths: set[str] = set()
    total_reads = 0
    rereads_after_write = 0

    for msg in contents:
        if not isinstance(msg, dict):
            continue
        for p in msg.get("parts") or []:
            if not isinstance(p, dict):
                continue
            fc = p.get("functionCall")
            if not isinstance(fc, dict):
                continue
            name = str(fc.get("name", ""))
            args = fc.get("args")
            if not isinstance(args, dict):
                continue
            raw_path = ""
            for pk in ("Path", "path", "TargetFile", "AbsolutePath", "file"):
                pv = args.get(pk)
                if isinstance(pv, str) and pv.strip():
                    raw_path = pv.strip().replace("\\", "/").lower()
                    break
            if not raw_path:
                continue
            if name in _WRITE_TOOL_NAMES:
                written.add(raw_path)
            elif name in _READ_TOOL_NAMES:
                total_reads += 1
                if raw_path in written:
                    rereads_after_write += 1
                    reread_paths.add(raw_path)

    return {
        "written_files": len(written),
        "total_reads": total_reads,
        "rereads_after_write": rereads_after_write,
        "reread_rate": round(rereads_after_write / total_reads, 4) if total_reads else 0.0,
        "reread_paths": sorted(reread_paths),
    }


def _hash_of(messages: list[Any], k: int) -> str:
    h = hashlib.sha256()
    for msg in messages[:k]:
        h.update(_dumps(msg).encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


DEFAULT_HELPER_MAX_BYTES = 3_072


def condense_helper_contents(
    contents: list[Any],
    *,
    max_bytes: int = DEFAULT_HELPER_MAX_BYTES,
    min_savings_chars: int = 1_024,
) -> tuple[list[Any], int, int]:
    """Condense oversized short IDE helper prompts (1..6 turns, e.g. sonar) while keeping head+tail."""
    if max_bytes <= 0 or not (1 <= len(contents) <= 6):
        return contents, 0, 0
    if not all(isinstance(msg, dict) and isinstance(msg.get("parts"), list) for msg in contents):
        return contents, 0, 0

    older_entries: list[tuple[int, int, int]] = []
    newest_entries: list[tuple[int, int, int]] = []
    older_bytes = 0
    newest_bytes = 0
    last_msg_idx = len(contents) - 1

    for msg_idx, msg in enumerate(contents):
        for part_idx, part in enumerate(msg["parts"]):
            if not isinstance(part, dict):
                continue
            if part.get("thought") or "thoughtSignature" in part or "functionCall" in part or "functionResponse" in part:
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                b = len(text.encode("utf-8"))
                if msg_idx < last_msg_idx:
                    older_entries.append((msg_idx, part_idx, b))
                    older_bytes += b
                else:
                    newest_entries.append((msg_idx, part_idx, b))
                    newest_bytes += b

    total_text_bytes = older_bytes + newest_bytes
    if total_text_bytes <= max_bytes or (not older_entries and not newest_entries):
        return contents, 0, 0

    # When multi-turn, condense older history first so a normal newest prompt passes verbatim.
    if len(contents) > 1 and older_entries:
        if newest_bytes <= max_bytes // 2:
            newest_budget = newest_bytes
            older_budget = max(0, max_bytes - newest_bytes)
        else:
            older_budget = max(0, int(max_bytes * (older_bytes / total_text_bytes)))
            newest_budget = max(0, max_bytes - older_budget)
    else:
        older_budget = 0
        newest_budget = max_bytes

    new_parts_by_msg: dict[int, list[Any]] = {}
    raw_chars = 0
    out_chars = 0

    def _condense_group(entries: list[tuple[int, int, int]], group_bytes: int, group_budget: int) -> int:
        nonlocal raw_chars, out_chars
        if group_bytes <= group_budget or not entries:
            return group_bytes

        min_floor = min(1024, max(200, group_budget // max(1, len(entries))))
        fixed_bytes = sum(b for _, _, b in entries if b <= min_floor)
        reducible = [(m, p, b) for m, p, b in entries if b > min_floor]
        alloc: dict[tuple[int, int], int] = {}

        while reducible:
            avail = max(0, group_budget - fixed_bytes)
            red_total = sum(b for _, _, b in reducible)
            if red_total <= avail:
                break
            eff_floor = min(min_floor, max(200, avail // len(reducible)))
            next_reducible: list[tuple[int, int, int]] = []
            changed = False
            for msg_idx, part_idx, b in reducible:
                share = int(avail * (b / red_total))
                if share >= b:
                    fixed_bytes += b
                    changed = True
                elif share < eff_floor:
                    cap = min(b, eff_floor)
                    alloc[(msg_idx, part_idx)] = cap
                    fixed_bytes += cap
                    changed = True
                else:
                    next_reducible.append((msg_idx, part_idx, b))
            reducible = next_reducible
            if not changed:
                for msg_idx, part_idx, b in reducible:
                    alloc[(msg_idx, part_idx)] = int(avail * (b / red_total))
                break

        actual_bytes = 0
        for msg_idx, part_idx, b in entries:
            part_budget = alloc.get((msg_idx, part_idx))
            if part_budget is None or b <= part_budget:
                actual_bytes += b
                continue
            parts = contents[msg_idx]["parts"]
            orig = parts[part_idx]["text"]
            res = condense(orig, max_bytes=part_budget)
            if res.condensed and len(res.text) < len(orig):
                if msg_idx not in new_parts_by_msg:
                    new_parts_by_msg[msg_idx] = list(parts)
                new_parts_by_msg[msg_idx][part_idx] = {**parts[part_idx], "text": res.text}
                raw_chars += len(orig)
                out_chars += len(res.text)
                actual_bytes += len(res.text.encode("utf-8"))
            else:
                actual_bytes += b
        return actual_bytes

    actual_older_bytes = _condense_group(older_entries, older_bytes, older_budget)
    if len(contents) > 1 and older_entries and newest_bytes > max_bytes // 2:
        newest_budget = max(0, max_bytes - actual_older_bytes)
    _condense_group(newest_entries, newest_bytes, newest_budget)

    if raw_chars - out_chars < min_savings_chars:
        return contents, 0, 0

    new_contents = [
        {**msg, "parts": new_parts_by_msg[idx]} if idx in new_parts_by_msg else msg
        for idx, msg in enumerate(contents)
    ]
    return new_contents, raw_chars, out_chars


DEFAULT_CHECKPOINT_MAX_BYTES = 2_000_000


def checkpoint_max_bytes_for_model(model: str) -> int:
    """Return a safe UTF-8 request-byte ceiling for native checkpoint summarization calls."""
    _ = (model or "").strip().lower()
    # Gemini 2.5 enforces a hard 1,048,576 input token cap (~3 MB of dense code/JSON);
    # capping at 2.0 MB (~680k tokens) leaves generous headroom for system/tools overhead.
    return DEFAULT_CHECKPOINT_MAX_BYTES


def _contents_utf8_bytes(contents: list[Any]) -> int:
    return len(_dumps(contents).encode("utf-8"))


def _strip_checkpoint_prefix_thoughts(
    messages: list[Any],
    *,
    strip_thought_signatures: bool,
) -> list[Any]:
    out: list[Any] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            out.append(dict(msg))
            continue
        new_parts: list[Any] = []
        for p in parts:
            if not isinstance(p, dict):
                new_parts.append(p)
                continue
            if p.get("thought"):
                continue
            if strip_thought_signatures or ("functionCall" not in p and "functionResponse" not in p):
                if "thoughtSignature" in p or "thought_signature" in p:
                    p = {k: v for k, v in p.items() if k not in {"thoughtSignature", "thought_signature"}}
            new_parts.append(p)
        if parts and not new_parts:
            new_parts = [{"text": "(thinking omitted)"}]
        out.append({**msg, "parts": new_parts})
    return out


def _hard_trim_text_head_tail(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    marker = "\n\n...[FROSTBYTE CHECKPOINT TRUNCATED MIDDLE]...\n\n"
    marker_bytes = len(marker.encode("utf-8"))
    if max_bytes <= marker_bytes + 32:
        return raw[-max(16, max_bytes):].decode("utf-8", errors="ignore")
    avail = max_bytes - marker_bytes
    head_b = int(avail * 0.40)
    tail_b = max(0, avail - head_b)
    head = raw[:head_b].decode("utf-8", errors="ignore")
    tail = raw[-tail_b:].decode("utf-8", errors="ignore") if tail_b > 0 else ""
    return f"{head}{marker}{tail}"


def _clamp_last_checkpoint_message(work: list[Any], max_bytes: int) -> list[Any]:
    if not work or _contents_utf8_bytes(work) <= max_bytes:
        return work
    last = work[-1]
    if not isinstance(last, dict) or not isinstance(last.get("parts"), list):
        return work
    prefix_bytes = _contents_utf8_bytes(work[:-1]) if len(work) > 1 else 2
    budget_for_last = max(1_024, max_bytes - prefix_bytes - 32)
    parts = list(last["parts"])
    text_indices = [
        idx
        for idx, p in enumerate(parts)
        if isinstance(p, dict) and isinstance(p.get("text"), str) and len(p["text"].encode("utf-8")) > 512
    ]
    if not text_indices:
        return work
    cur_last_bytes = _contents_utf8_bytes([last])
    excess = max(0, cur_last_bytes - budget_for_last)
    if excess <= 0:
        return work
    total_text_bytes = sum(len(parts[idx]["text"].encode("utf-8")) for idx in text_indices)
    new_parts = list(parts)
    for idx in text_indices:
        orig_text = parts[idx]["text"]
        orig_b = len(orig_text.encode("utf-8"))
        share_cut = int(excess * (orig_b / max(1, total_text_bytes))) + 64
        target_b = max(256, orig_b - share_cut)
        new_parts[idx] = {**parts[idx], "text": _hard_trim_text_head_tail(orig_text, target_b)}
    return [*work[:-1], {**last, "parts": new_parts}]


def compact_checkpoint_contents(
    contents: list[Any],
    *,
    max_bytes: int = DEFAULT_CHECKPOINT_MAX_BYTES,
    strip_thought_signatures: bool = False,
) -> dict[str, Any]:
    """Statelessly shrink an oversized native checkpoint payload under ``max_bytes``."""
    if max_bytes <= 0 or not isinstance(contents, list) or not contents:
        raw_chars = sum(len(_dumps(m)) for m in contents) if isinstance(contents, list) else 0
        return {
            "changed": False,
            "contents": contents,
            "raw_chars": raw_chars,
            "out_chars": raw_chars,
            "boundary": 0,
        }

    raw_chars = sum(len(_dumps(m)) for m in contents)
    if _contents_utf8_bytes(contents) <= max_bytes:
        return {
            "changed": False,
            "contents": contents,
            "raw_chars": raw_chars,
            "out_chars": raw_chars,
            "boundary": 0,
        }

    last_msg = contents[-1]
    if len(contents) > 1:
        cleaned_prefix = _strip_checkpoint_prefix_thoughts(
            contents[:-1],
            strip_thought_signatures=strip_thought_signatures,
        )
        prefix_sum, _, _ = summarize_segment(cleaned_prefix, drop_old_thoughts=True)
        work: list[Any] = [*prefix_sum, last_msg]
        if _contents_utf8_bytes(work) <= max_bytes:
            return {
                "changed": True,
                "contents": work,
                "raw_chars": raw_chars,
                "out_chars": sum(len(_dumps(m)) for m in work),
                "boundary": 0,
            }
    else:
        work = list(contents)

    boundary = 0
    if len(work) >= 3 and _contents_utf8_bytes(work) > max_bytes:
        placed = False
        for keep in (4, 2, 1, 0):
            split_idx = _find_compaction_target(work, keep_recent_turns=keep)
            if split_idx < 2:
                continue
            tail = work[split_idx:]
            tail_bytes = _contents_utf8_bytes(tail)
            if tail_bytes + 4_096 > max_bytes:
                continue
            pair_budget = max(4_000, min(60_000, max_bytes - tail_bytes - 2_048))
            pair, _ = build_compaction_pair(work[:split_idx], budget=pair_budget)
            candidate = [*pair, *tail]
            if _contents_utf8_bytes(candidate) <= max_bytes:
                work = candidate
                boundary = split_idx
                placed = True
                break
        if not placed:
            last_bytes = _contents_utf8_bytes([last_msg])
            pair_budget = max(4_000, min(60_000, max(4_000, max_bytes - last_bytes - 2_048)))
            pair, _ = build_compaction_pair(work[:-1], budget=pair_budget)
            work = [*pair, last_msg]
            boundary = len(contents) - 1

    if _contents_utf8_bytes(work) > max_bytes:
        if 1 <= len(work) <= 6:
            condensed, _, _ = condense_helper_contents(work, max_bytes=max_bytes, min_savings_chars=0)
            work = condensed
        if _contents_utf8_bytes(work) > max_bytes:
            work = _clamp_last_checkpoint_message(work, max_bytes)

    return {
        "changed": True,
        "contents": work,
        "raw_chars": raw_chars,
        "out_chars": sum(len(_dumps(m)) for m in work),
        "boundary": boundary,
    }
