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
DEFAULT_EXTEND_MIN = 14
DEFAULT_EXTEND_MIN_CHARS = 36_000  # minimum raw delta chars (~9k tokens) before invalidating frozen prefix cache
DEFAULT_EXTEND_FORCE_CHARS = 72_000  # force boundary extension when delta chars grow past ~18k tokens
DEFAULT_TAIL_EAGER_MIN_CHARS = 20_000  # only rewrite oversized tail command responses to preserve tail cache
DEFAULT_MIN_REWRITE_SAVINGS_CHARS = 8_000  # minimum actual chars removed (~2k tok) to justify a non-compact cache bust
DEFAULT_TEXT_THRESHOLD = 400  # chars; shorter text turns pass through
DEFAULT_RESPONSE_BUDGET = 250  # max chars for a condensed functionResponse payload
DEFAULT_READ_RESPONSE_BUDGET = 600  # preserve more context for file-read tools to avoid re-reads
DEFAULT_CALL_ARG_BUDGET = 200  # max chars per string arg inside unsigned functionCall.args
DEFAULT_CALL_CONTENT_BUDGET = 300  # larger budget for file Content/Target/Replacement anchors
DEFAULT_CALL_ARG_TIER = "content"  # rollout tier: off | safe | content | all
COMPACT_FORMAT_VERSION = "v2.1"
DEFAULT_COMPACT_MIN_MESSAGES = 36
DEFAULT_COMPACT_MIN_CHARS = 96_000
DEFAULT_COMPACT_MIN_SIG_CHARS = 30_000
DEFAULT_COMPACT_SUMMARY_BUDGET = 3_500
DEFAULT_STRIP_NON_FC_SIGNATURES = True
_COMPACT_ACK_TEXT = "Understood. Continuing from the compacted conversation state above."
_READ_TOOL_NAMES = frozenset({"read_file", "view_file", "sqz_read_file", "get_code_snippet"})
_EAGER_RESPONSE_TOOL_NAMES = frozenset({"run_command", "exec_command", "shell_command"})
_WRITE_TOOL_NAMES = frozenset({"write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "write_to_file"})
_CALL_ARG_SAFE_KEYS = frozenset({"code", "plan", "commandline", "prompt", "brief", "script", "query", "message"})
_CALL_ARG_CONTENT_KEYS = frozenset({"content", "codecontent"})
_CALL_ARG_EDIT_KEYS = frozenset({"target", "replacement", "targetcontent", "replacementcontent"})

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


def _is_function_call_part(part: dict[str, Any]) -> bool:
    return part.get("functionCall") is not None or part.get("function_call") is not None


def _part_sig_chars(part: dict[str, Any]) -> int:
    total = 0
    for sig_key in ("thoughtSignature", "thought_signature"):
        sig = part.get(sig_key)
        if isinstance(sig, str) and sig:
            total += len(sig)
    return total


def _segment_sig_chars(segment: list[Any]) -> int:
    """Count total thoughtSignature characters across all parts in a segment."""
    total = 0
    for msg in segment:
        if not isinstance(msg, dict):
            continue
        for part in msg.get("parts") or ():
            if isinstance(part, dict):
                total += _part_sig_chars(part)
    return total


def _count_non_fc_sig_parts(messages: list[Any]) -> int:
    """Count parts carrying a thoughtSignature without a functionCall."""
    count = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        for part in msg.get("parts") or ():
            if isinstance(part, dict) and not _is_function_call_part(part) and _part_sig_chars(part) > 0:
                count += 1
    return count


def _summarize_part(
    part: dict[str, Any],
    *,
    text_threshold: int,
    response_budget: int,
    condense_fn: Condenser,
    call_arg_budget: int = DEFAULT_CALL_ARG_BUDGET,
    call_arg_tier: str = DEFAULT_CALL_ARG_TIER,
    prune_thought: bool = False,
    strip_non_fc_signatures: bool = False,
    condense_signed_fc_args: bool = False,
    read_response_budget: int | None = None,
) -> dict[str, Any]:
    if part.get("thoughtSignature") or part.get("thought_signature"):
        if _is_function_call_part(part):
            if not condense_signed_fc_args:
                return part
        elif not strip_non_fc_signatures:
            return part
        else:
            part = {k: v for k, v in part.items() if k not in {"thoughtSignature", "thought_signature"}}
            if not part:
                return {}
    if part.get("thought"):
        if prune_thought and isinstance(part.get("text"), str) and part["text"]:
            return {**part, "text": ""}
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
        read_floor = DEFAULT_READ_RESPONSE_BUDGET if read_response_budget is None else read_response_budget
        budget = max(response_budget, read_floor) if name in _READ_TOOL_NAMES else response_budget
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


def _summarize_parts_with_policy(
    parts: list[Any],
    *,
    text_threshold: int,
    response_budget: int,
    call_arg_budget: int,
    call_arg_tier: str,
    prune_thought: bool,
    strip_non_fc_signatures: bool,
    condense_signed_fc_args: bool = False,
    read_response_budget: int | None = None,
    condense_fn: Condenser,
    protected_part: Any = None,
) -> list[Any]:
    """Summarize parts while omitting empty standalone signature-only shells unless all parts vanish."""
    mapped: list[tuple[Any, Any]] = []
    for p in parts:
        if isinstance(p, dict) and p is not protected_part:
            sp = _summarize_part(
                p,
                text_threshold=text_threshold,
                response_budget=response_budget,
                call_arg_budget=call_arg_budget,
                call_arg_tier=call_arg_tier,
                prune_thought=prune_thought,
                strip_non_fc_signatures=strip_non_fc_signatures,
                condense_signed_fc_args=condense_signed_fc_args,
                read_response_budget=read_response_budget,
                condense_fn=condense_fn,
            )
            mapped.append((p, sp))
        else:
            mapped.append((p, p))
    kept = [sp for _, sp in mapped if sp != {}]
    return kept if kept else [orig for orig, _ in mapped]


def summarize_segment(
    messages: list[Any],
    *,
    text_threshold: int = DEFAULT_TEXT_THRESHOLD,
    response_budget: int = DEFAULT_RESPONSE_BUDGET,
    call_arg_budget: int = DEFAULT_CALL_ARG_BUDGET,
    call_arg_tier: str = DEFAULT_CALL_ARG_TIER,
    prune_thought: bool = True,
    strip_non_fc_signatures: bool = False,
    condense_signed_fc_args: bool = False,
    read_response_budget: int | None = None,
    condense_fn: Condenser | None = None,
) -> tuple[list[Any], int, int]:
    """Summarize a message segment; deterministic for identical input."""
    condense_fn = condense_fn or _default_condense
    raw_chars = sum(len(_dumps(m)) for m in messages)
    out_messages: list[Any] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out_messages.append(msg)
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            out_messages.append(msg)
            continue
        new_parts = _summarize_parts_with_policy(
            parts,
            text_threshold=text_threshold,
            response_budget=response_budget,
            call_arg_budget=call_arg_budget,
            call_arg_tier=call_arg_tier,
            prune_thought=prune_thought,
            strip_non_fc_signatures=strip_non_fc_signatures,
            condense_signed_fc_args=condense_signed_fc_args,
            read_response_budget=read_response_budget,
            condense_fn=condense_fn,
        )
        out_messages.append({**msg, "parts": new_parts})
    out_chars = sum(len(_dumps(m)) for m in out_messages)
    return out_messages, raw_chars, out_chars


def condense_checkpoint_contents(
    contents: list[Any],
    *,
    text_threshold: int = 400,
    response_budget: int = 350,
    call_arg_budget: int = 250,
    call_arg_tier: str = "all",
    condense_signed_fc_args: bool = True,
    read_response_budget: int | None = None,
    min_savings_chars: int = 512,
    condense_fn: Condenser | None = None,
) -> tuple[list[Any], int, int]:
    """Condense uncached native checkpoint payloads while preserving the summary prompt."""
    if not isinstance(contents, list) or not contents:
        return contents, 0, 0

    raw_chars = sum(len(_dumps(m)) for m in contents)
    condense_fn = condense_fn or _default_condense
    eff_read_budget = response_budget if read_response_budget is None else read_response_budget

    if len(contents) == 1:
        msg = contents[0]
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
            return contents, 0, 0
        parts = msg["parts"]
        protected = None
        for p in parts:
            if (
                isinstance(p, dict)
                and isinstance(p.get("text"), str)
                and "write a continuation summary" in p["text"].lower()
            ):
                protected = p
                break
        if len(parts) <= 1 or protected is None:
            return contents, 0, 0
        new_parts = _summarize_parts_with_policy(
            parts,
            text_threshold=text_threshold,
            response_budget=response_budget,
            call_arg_budget=call_arg_budget,
            call_arg_tier=call_arg_tier,
            prune_thought=True,
            strip_non_fc_signatures=True,
            condense_signed_fc_args=condense_signed_fc_args,
            read_response_budget=eff_read_budget,
            condense_fn=condense_fn,
            protected_part=protected,
        )
        out_contents = [{**msg, "parts": new_parts}]
    else:
        hist_condensed, _, _ = summarize_segment(
            contents[:-1],
            text_threshold=text_threshold,
            response_budget=response_budget,
            call_arg_budget=call_arg_budget,
            call_arg_tier=call_arg_tier,
            prune_thought=True,
            strip_non_fc_signatures=True,
            condense_signed_fc_args=condense_signed_fc_args,
            read_response_budget=eff_read_budget,
            condense_fn=condense_fn,
        )
        last = contents[-1]
        if isinstance(last, dict) and isinstance(last.get("parts"), list):
            clean_last_parts: list[Any] = []
            for p in last["parts"]:
                if (
                    isinstance(p, dict)
                    and not _is_function_call_part(p)
                    and ("thoughtSignature" in p or "thought_signature" in p)
                ):
                    cleaned = {
                        k: v for k, v in p.items() if k not in {"thoughtSignature", "thought_signature"}
                    }
                    if cleaned:
                        clean_last_parts.append(cleaned)
                else:
                    clean_last_parts.append(p)
            last_msg = {**last, "parts": clean_last_parts or last["parts"]}
        else:
            last_msg = last
        out_contents = [*hist_condensed, last_msg]

    out_chars = sum(len(_dumps(m)) for m in out_contents)
    if raw_chars - out_chars < max(1, min_savings_chars):
        return contents, 0, 0
    return out_contents, raw_chars, out_chars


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

    def clear(self) -> None:
        """Drop all cached entries in memory and on disk."""
        self._data.clear()
        self._entry_json.clear()
        self._sorted_desc = []
        if self.path.is_file():
            try:
                self.path.unlink()
            except OSError:
                pass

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

    pending: list[tuple[str, str]] = []
    for msg in contents[:-1]:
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


def _epoch_cache_key(
    raw_prefix_hash: str,
    model: str,
    context_config_hash: str,
    format_version: str = COMPACT_FORMAT_VERSION,
) -> str:
    """Compute a deterministic cache key for a compacted epoch bound to model and context config."""
    payload = _dumps([format_version, model, context_config_hash, raw_prefix_hash])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _extract_path_from_args(args: dict[str, Any]) -> str:
    for pk in ("Path", "path", "TargetFile", "AbsolutePath", "file"):
        pv = args.get(pk)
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


def _extract_compact_signals(segment: list[Any]) -> dict[str, Any]:
    """Collect deterministic signals from a completed history segment for compaction."""
    user_requests: list[str] = []
    writes: dict[str, str] = {}
    reads: list[str] = []
    reads_seen: set[str] = set()
    pending_cmds: dict[str, str] = {}
    pending_cmd_queue: list[str] = []
    commands: list[tuple[str, str]] = []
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
            if txt:
                user_requests.append(select_key_lines(txt, 260))
            continue

        for part in parts:
            if not isinstance(part, dict):
                continue
            fc = part.get("functionCall")
            if isinstance(fc, dict):
                name = str(fc.get("name", ""))
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                if name in _WRITE_TOOL_NAMES:
                    path = _extract_path_from_args(args)
                    if path:
                        writes.pop(path, None)
                        writes[path] = _format_write_anchor(name, path, args)
                elif name in _READ_TOOL_NAMES:
                    path = _extract_path_from_args(args)
                    if path and path not in reads_seen:
                        reads_seen.add(path)
                        reads.append(path)
                elif name in _EAGER_RESPONSE_TOOL_NAMES:
                    cmd = ""
                    for ck in ("CommandLine", "command", "cmd", "script"):
                        cv = args.get(ck)
                        if isinstance(cv, str) and cv.strip():
                            cmd = _WS_RE.sub(" ", cv.strip())[:140]
                            break
                    call_id = fc.get("id")
                    if isinstance(call_id, str) and call_id:
                        pending_cmds[call_id] = cmd or name
                    else:
                        pending_cmd_queue.append(cmd or name)
                continue

            fr = part.get("functionResponse")
            if isinstance(fr, dict):
                name = str(fr.get("name", ""))
                if name in _EAGER_RESPONSE_TOOL_NAMES:
                    resp_text = _extract_response_text(fr.get("response"), budget=260)
                    out_summary = select_key_lines(resp_text, 260) if resp_text else "(empty)"
                    call_id = fr.get("id")
                    if isinstance(call_id, str) and call_id in pending_cmds:
                        cmd_label = pending_cmds.pop(call_id)
                    elif pending_cmd_queue:
                        cmd_label = pending_cmd_queue.pop(0)
                    else:
                        cmd_label = name
                    commands.append((cmd_label, _WS_RE.sub(" ", out_summary.strip())[:240]))
                continue

            if role == "model" and not part.get("thought") and isinstance(part.get("text"), str):
                txt = part["text"].strip()
                if txt:
                    assistant_conclusions.append(select_key_lines(txt, 500))

    return {
        "user_requests": user_requests,
        "writes": list(writes.values()),
        "reads": reads,
        "commands": commands,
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
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Deterministically compact completed history into a clean (user, model) pair within budget."""
    budget = max(512, int(budget))
    breakdown = measure_contents_breakdown(segment)
    signals = _extract_compact_signals(segment)

    header = (
        f"[FROSTBYTE_AUTO_COMPACT format={COMPACT_FORMAT_VERSION} "
        f"compacted_messages={len(segment)} raw_chars={breakdown['total_chars']} "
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
    conc_items = [f"- {c}" for c in signals["assistant_conclusions"][-3:]]

    rem = max(0, budget - len(header))
    sections_spec = [
        ("## User Requests", req_items, int(rem * 0.25)),
        ("## Files Modified & Read", write_items, int(rem * 0.30)),
        ("## Commands & Outcomes", cmd_items, int(rem * 0.25)),
        ("## Recent Assistant Conclusions", conc_items, rem),
    ]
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

    pair = [
        {"role": "user", "parts": [{"text": summary_text}]},
        {"role": "model", "parts": [{"text": _COMPACT_ACK_TEXT}]},
    ]
    out_chars = len(_dumps(pair[0])) + len(_dumps(pair[1]))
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
) -> str:
    """Build a compact prompt for a small LLM to summarize ``segment`` into a structured handoff."""
    budget = max(512, int(budget))
    det_pair, _ = build_compaction_pair(segment, budget=min(budget, 4_000))
    det_summary = det_pair[0]["parts"][0]["text"]

    snippets: list[str] = []
    used = 0
    for idx, msg in enumerate(segment):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "user")
        for part in msg.get("parts") or []:
            if not isinstance(part, dict):
                continue
            txt = part.get("text")
            if isinstance(txt, str) and txt.strip() and not part.get("thought"):
                line = f"[{idx}:{role}] {txt.strip()[:600]}"
                if used + len(line) > max_input_chars:
                    break
                snippets.append(line)
                used += len(line) + 1
        if used >= max_input_chars:
            break

    transcript = "\n".join(snippets)
    return (
        "Summarize this coding conversation segment into a concise, factual state handoff "
        f"(strictly under {budget} characters). Preserve: user goals, key architectural decisions, "
        "exact file paths/symbols modified or verified, command/test outcomes, and open tasks. "
        "Do not invent details.\n\n"
        f"### Extracted Signals\n{det_summary}\n\n"
        f"### Conversation Excerpts\n{transcript}"
    )


def build_llm_compaction_pair(
    summary_text: str,
    raw_segment: list[Any],
    *,
    budget: int = DEFAULT_COMPACT_SUMMARY_BUDGET,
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
    pair = [
        {"role": "user", "parts": [{"text": header + body}]},
        {"role": "model", "parts": [{"text": _COMPACT_ACK_TEXT}]},
    ]
    out_chars = len(_dumps(pair[0])) + len(_dumps(pair[1]))
    return pair, {
        "raw_chars": breakdown["total_chars"],
        "out_chars": out_chars,
        "thought_signature_chars": breakdown["thought_signature_chars"],
        "thought_signature_count": breakdown["thought_signature_count"],
    }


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
        min_rewrite_savings_chars: int = DEFAULT_MIN_REWRITE_SAVINGS_CHARS,
        strip_non_fc_signatures: bool = DEFAULT_STRIP_NON_FC_SIGNATURES,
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
        self.min_rewrite_savings_chars = max(0, int(min_rewrite_savings_chars))
        self.strip_non_fc_signatures = bool(strip_non_fc_signatures)
        self.condense_fn = condense_fn
        self._tail_response_cache: OrderedDict[bytes, tuple[dict[str, Any], int, int]] = OrderedDict()

    def _rewrite(self, messages: list[Any]) -> tuple[list[Any], int, int]:
        return summarize_segment(
            messages,
            text_threshold=self.text_threshold,
            response_budget=self.response_budget,
            call_arg_budget=self.call_arg_budget,
            call_arg_tier=self.call_arg_tier,
            strip_non_fc_signatures=self.strip_non_fc_signatures,
            condense_fn=self.condense_fn,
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
        self, parts: list[Any], *, protected_part: Any = None
    ) -> tuple[list[Any], int, int]:
        condense_fn = self.condense_fn or _default_condense
        raw_chars = sum(len(_dumps(p)) for p in parts)
        out_parts = _summarize_parts_with_policy(
            parts,
            text_threshold=self.text_threshold,
            response_budget=self.response_budget,
            call_arg_budget=self.call_arg_budget,
            call_arg_tier=self.call_arg_tier,
            prune_thought=False,
            strip_non_fc_signatures=self.strip_non_fc_signatures,
            condense_fn=condense_fn,
            protected_part=protected_part,
        )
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
        self, msg: Any, *, tail_parts: int = DEFAULT_TAIL_PARTS, protect_latest_response: bool = False
    ) -> tuple[Any, dict[str, Any]]:
        """Freeze rewritten parts[:cutoff] in FrozenPrefixStore for n < 3 payloads."""
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list) or not msg["parts"]:
            return msg, {"boundary": 0, "fresh": False, "extended": False, "raw_chars": 0, "out_chars": 0, "prefix_saved_chars": 0}
        parts = msg["parts"]
        protected_part = next(
            (p for p in reversed(parts) if isinstance(p, dict) and "functionResponse" in p),
            None,
        ) if protect_latest_response else None
        if len(parts) <= tail_parts:
            # One-shot 1-2 part payload: condense without polluting FrozenPrefixStore.
            new_parts, raw_c, out_c = self._summarize_parts_list(parts, protected_part=protected_part)
            changed = out_c < raw_c
            return {**msg, "parts": new_parts if changed else parts}, {
                "boundary": len(parts) if changed else 0,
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
                "fresh": out_c < raw_c,
                "extended": False,
                "raw_chars": raw_c if out_c < raw_c else 0,
                "out_chars": out_c if out_c < raw_c else 0,
                "prefix_saved_chars": 0,
            }

        p_hashes = prefix_hashes(parts, seed=b"parts\x00")
        best = self._find_best(p_hashes, len(parts))
        if best is None:
            head_parts, raw_c, out_c = self._summarize_parts_list(parts[:cutoff], protected_part=protected_part)
            self.store.put(p_hashes[cutoff - 1], cutoff, head_parts, raw_chars=raw_c, out_chars=out_c)
            tail_out = self._summarize_tail_oversized(parts[cutoff:], protected_part=protected_part)
            return {**msg, "parts": head_parts + tail_out}, {
                "boundary": cutoff,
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
                "fresh": False,
                "extended": False,
                "raw_chars": 0,
                "out_chars": 0,
                "prefix_saved_chars": saved,
            }

        seg, raw_c, out_c = self._summarize_parts_list(parts[k:cutoff], protected_part=protected_part)
        combined = best["messages"] + seg
        total_raw = int(best.get("raw_chars", 0)) + raw_c
        total_out = int(best.get("out_chars", 0)) + out_c
        self.store.put(p_hashes[cutoff - 1], cutoff, combined, raw_chars=total_raw, out_chars=total_out)
        tail_out = self._summarize_tail_oversized(parts[cutoff:], protected_part=protected_part)
        return {**msg, "parts": combined + tail_out}, {
            "boundary": cutoff,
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
            if 0 < k < n and entry.get("hash") == _epoch_cache_key(hashes[k - 1], model, context_config_hash):
                h = entry.get("hash")
                if isinstance(h, str):
                    self.compact_store.touch(h)
                return entry
        return None

    def _apply_epoch_compaction(
        self,
        contents: list[Any],
        *,
        model: str,
        context_config_hash: str,
        compact_min_messages: int,
        compact_min_chars: int,
        compact_min_sig_chars: int,
        compact_summary_budget: int,
    ) -> dict[str, Any] | None:
        if self.compact_store is None or len(contents) < 3:
            return None
        n = len(contents)
        hashes = prefix_hashes(contents)
        best = self._find_best_compact_epoch(hashes, n, model, context_config_hash)

        if is_complete_compaction_boundary(contents):
            target = n - 1
            should_compact = False
            if best is None:
                if (
                    target >= compact_min_messages
                    or sum(len(_dumps(m)) for m in contents[:target]) >= compact_min_chars
                    or (compact_min_sig_chars > 0 and _segment_sig_chars(contents[:target]) >= compact_min_sig_chars)
                ):
                    should_compact = True
            else:
                prev_k = int(best["len"])
                if target > prev_k and (
                    (target - prev_k) >= compact_min_messages
                    or sum(len(_dumps(m)) for m in contents[prev_k:target]) >= compact_min_chars
                    or (
                        compact_min_sig_chars > 0
                        and _segment_sig_chars(contents[prev_k:target]) >= compact_min_sig_chars
                    )
                ):
                    should_compact = True

            if should_compact:
                pair, cstats = build_compaction_pair(contents[:target], budget=compact_summary_budget)
                raw_total = int(cstats["raw_chars"])
                out_pair = int(cstats["out_chars"])
                prev_raw = int(best.get("raw_chars", 0)) if best is not None else 0
                prev_out = int(best.get("out_chars", 0)) if best is not None else 0
                raw_delta = max(0, raw_total - prev_raw) if best is not None else raw_total
                out_delta = max(0, out_pair - prev_out) if best is not None else out_pair
                epoch_key = _epoch_cache_key(hashes[target - 1], model, context_config_hash)
                self.compact_store.put(epoch_key, target, pair, raw_chars=raw_total, out_chars=out_pair)
                return {
                    "contents": pair + list(contents[target:]),
                    "messages": n,
                    "boundary": target,
                    "compact_boundary": target,
                    "compact_epoch_key": epoch_key,
                    "compacted": True,
                    "compact_fresh": best is None,
                    "compact_extended": best is not None,
                    "compact_raw_chars": raw_total,
                    "compact_out_chars": out_pair,
                    "fresh": best is None,
                    "extended": best is not None,
                    "raw_chars": raw_delta,
                    "out_chars": out_delta,
                    "prefix_saved_chars": max(0, raw_total - out_pair),
                    "tail_rewritten": False,
                    "tail_raw_chars": 0,
                    "tail_out_chars": 0,
                }

        if best is None:
            return None

        k = int(best["len"])
        base_out = list(best["messages"]) + list(contents[k:])
        tail_out, tail_rewritten, tail_raw, tail_out_chars = self._apply_tail_eager_responses(
            base_out, start=len(best["messages"])
        )
        saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
        res: dict[str, Any] = {
            "contents": tail_out,
            "messages": n,
            "boundary": k,
            "compact_boundary": k,
            "compacted": True,
            "compact_fresh": False,
            "compact_extended": False,
            "compact_raw_chars": 0,
            "compact_out_chars": 0,
            "fresh": False,
            "extended": False,
            "raw_chars": 0,
            "out_chars": 0,
            "prefix_saved_chars": saved,
        }
        if tail_rewritten:
            res["tail_rewritten"] = True
            res["tail_raw_chars"] = tail_raw
            res["tail_out_chars"] = tail_out_chars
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
        compact_min_sig_chars: int = DEFAULT_COMPACT_MIN_SIG_CHARS,
        compact_summary_budget: int = DEFAULT_COMPACT_SUMMARY_BUDGET,
    ) -> dict[str, Any]:
        """Rewrite the frozen prefix and newly visible noisy tool responses."""
        defer_prefix = False
        if auto_compact:
            compacted_res = self._apply_epoch_compaction(
                contents,
                model=model,
                context_config_hash=context_config_hash,
                compact_min_messages=compact_min_messages,
                compact_min_chars=compact_min_chars,
                compact_min_sig_chars=compact_min_sig_chars,
                compact_summary_budget=compact_summary_budget,
            )
            if compacted_res is not None:
                compacted_res.setdefault("non_fc_sigs_stripped", 0)
                return compacted_res
            if self.compact_store is not None and len(contents) >= 3:
                has_frozen = self._find_best(prefix_hashes(contents), len(contents)) is not None
                if (
                    not has_frozen
                    and sum(len(_dumps(m)) for m in contents) < int(compact_min_chars * 1.5)
                    and (compact_min_sig_chars <= 0 or _segment_sig_chars(contents) < int(compact_min_sig_chars * 1.5))
                ):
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
            result = self._apply_prefix(contents)
        result.setdefault("compacted", False)
        result.setdefault("compact_boundary", 0)
        result.setdefault("compact_raw_chars", 0)
        result.setdefault("compact_out_chars", 0)
        result["non_fc_sigs_stripped"] = (
            max(0, _count_non_fc_sig_parts(contents) - _count_non_fc_sig_parts(result["contents"]))
            if not result.get("skipped")
            else 0
        )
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
            return result

        start = max(0, min(len(contents), int(result["boundary"])))
        rewritten = result["contents"]
        out_contents, tail_rewritten, raw_chars, out_chars = self._apply_tail_eager_responses(rewritten, start)
        if tail_rewritten:
            result["contents"] = out_contents
            result["tail_rewritten"] = True
            result["tail_raw_chars"] = raw_chars
            result["tail_out_chars"] = out_chars
            result.pop("skipped", None)
        return result

    def _apply_prefix(self, contents: list[Any]) -> dict[str, Any]:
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

        size_triggered = False
        total_chars = 0
        if n < self.min_messages:
            total_chars = sum(len(_dumps(m)) for m in contents)
            if total_chars < self.min_chars:
                stats["skipped"] = True
                return {"contents": contents, **stats}
            size_triggered = True

        # Frozen parts-level condensation when there are very few messages (n=1 or n=2)
        if size_triggered and n < 3:
            if n == 1:
                new_msg, pstats = self._apply_parts_frozen(contents[0], protect_latest_response=True)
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
                head0, raw0, out0 = self._rewrite(contents[:1])
                self.store.put(m0_hashes[0], 1, head0, raw_chars=raw0, out_chars=out0)
                fresh0 = True
            else:
                head0 = best0["messages"]
                saved0 = max(0, int(best0.get("raw_chars", 0)) - int(best0.get("out_chars", 0)))

            new_m1, pstats = self._apply_parts_frozen(contents[1], protect_latest_response=True)
            stats.update(
                boundary=max(1, int(pstats["boundary"])),
                fresh=fresh0 or pstats["fresh"],
                extended=pstats["extended"],
                raw_chars=raw0 + pstats["raw_chars"],
                out_chars=out0 + pstats["out_chars"],
                prefix_saved_chars=saved0 + pstats["prefix_saved_chars"],
            )
            return {"contents": head0 + [new_m1], **stats}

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
            rewritten, raw, out = self._rewrite(contents[:target])
            saved = raw - out
            if saved <= 0 or (self.min_rewrite_savings_chars > 0 and saved < self.min_rewrite_savings_chars):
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

        delta_raw = (
            sum(len(_dumps(m)) for m in contents[k:target])
            if (self.extend_min_chars > 0 or self.extend_force_chars > 0)
            else 0
        )
        force_by_size = (
            self.extend_force_chars > 0
            and self.extend_min_chars > 0
            and delta_raw >= self.extend_force_chars
        )
        if not force_by_size and (
            (target - k < self.extend_min)
            or (self.extend_min_chars > 0 and delta_raw < self.extend_min_chars)
        ):
            # Below extend thresholds: keep frozen boundary (cache stays hot).
            saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
            stats.update(boundary=k, raw_chars=0, out_chars=0, prefix_saved_chars=saved)
            return {"contents": best["messages"] + contents[k:], **stats}

        # Boundary advances only when both message count and char delta exceed thresholds.
        seg, raw, out = self._rewrite(contents[k:target])
        seg_saved = raw - out
        if seg_saved <= 0 or (self.min_rewrite_savings_chars > 0 and seg_saved < self.min_rewrite_savings_chars):
            prev_saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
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


_MULTI_BLANK_RE = re.compile(r"\n{3,}")
_TRAILING_SPACE_RE = re.compile(r"[ \t]+(?=\n|$)")
_NORM_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _minify_prose(text: str) -> str:
    """Trim trailing spaces and excessive blank lines while preserving markdown structure."""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    norm = _TRAILING_SPACE_RE.sub("", norm)
    norm = _MULTI_BLANK_RE.sub("\n\n", norm)
    return norm.strip()


def minify_system_instruction(system_instruction: Any) -> tuple[Any, int, int]:
    """Deterministically compact whitespace in systemInstruction parts."""
    raw_chars = len(_dumps(system_instruction))
    if isinstance(system_instruction, str):
        minified = _minify_prose(system_instruction)
        out_chars = len(_dumps(minified))
        return (
            (minified, raw_chars, out_chars)
            if out_chars < raw_chars
            else (system_instruction, raw_chars, raw_chars)
        )
    if not isinstance(system_instruction, dict):
        return system_instruction, raw_chars, raw_chars
    parts = system_instruction.get("parts")
    if not isinstance(parts, list):
        return system_instruction, raw_chars, raw_chars
    changed = False
    new_parts: list[Any] = []
    for p in parts:
        if isinstance(p, dict) and isinstance(p.get("text"), str):
            trimmed = _minify_prose(p["text"])
            if trimmed != p["text"]:
                new_parts.append({**p, "text": trimmed})
                changed = True
                continue
        new_parts.append(p)
    if not changed:
        return system_instruction, raw_chars, raw_chars
    out_obj = {**system_instruction, "parts": new_parts}
    out_chars = len(_dumps(out_obj))
    if out_chars >= raw_chars:
        return system_instruction, raw_chars, raw_chars
    return out_obj, raw_chars, out_chars


def _minify_schema_node(node: Any, *, prop_name: str = "") -> tuple[Any, bool]:
    """Compact parameter schema whitespace and drop redundant auto-generated titles."""
    if not isinstance(node, dict):
        return node, False
    out: dict[str, Any] = {}
    changed = False
    prop_norm = _NORM_ALNUM_RE.sub("", prop_name.lower()) if prop_name else ""
    for k, v in node.items():
        if k == "$comment":
            changed = True
            continue
        if k == "title" and prop_norm and isinstance(v, str):
            if _NORM_ALNUM_RE.sub("", v.lower()) == prop_norm:
                changed = True
                continue
        if k == "description" and isinstance(v, str):
            compact = " ".join(v.split())
            if not compact:
                changed = True
                continue
            if compact != v:
                out[k] = compact
                changed = True
                continue
        elif k == "properties" and isinstance(v, dict):
            new_props: dict[str, Any] = {}
            props_changed = False
            for pk, pv in v.items():
                nv, nc = _minify_schema_node(pv, prop_name=str(pk))
                new_props[pk] = nv
                if nc:
                    props_changed = True
            if props_changed:
                out[k] = new_props
                changed = True
                continue
        elif k in {"items", "additionalProperties"} and isinstance(v, dict):
            nv, nc = _minify_schema_node(v)
            if nc:
                out[k] = nv
                changed = True
                continue
        elif k in {"anyOf", "oneOf", "allOf"} and isinstance(v, list):
            new_list: list[Any] = []
            list_changed = False
            for item in v:
                ni, ic = _minify_schema_node(item)
                new_list.append(ni)
                if ic:
                    list_changed = True
            if list_changed:
                out[k] = new_list
                changed = True
                continue
        out[k] = v
    return (out, True) if changed else (node, False)


def minify_tools(tools: Any) -> tuple[Any, int, int]:
    """Deterministically compact tool descriptions and JSON parameter schemas."""
    if not isinstance(tools, list):
        raw_chars = len(_dumps(tools))
        return tools, raw_chars, raw_chars
    raw_chars = len(_dumps(tools))
    changed = False
    new_tools: list[Any] = []
    for entry in tools:
        if not isinstance(entry, dict) or not isinstance(entry.get("functionDeclarations"), list):
            new_tools.append(entry)
            continue
        new_decls: list[Any] = []
        entry_changed = False
        for decl in entry["functionDeclarations"]:
            if not isinstance(decl, dict):
                new_decls.append(decl)
                continue
            new_decl = dict(decl)
            decl_changed = False
            desc = decl.get("description")
            if isinstance(desc, str):
                trimmed = _minify_prose(desc)
                if trimmed != desc:
                    new_decl["description"] = trimmed
                    decl_changed = True
            for schema_key in ("parameters", "parametersJsonSchema"):
                schema_val = decl.get(schema_key)
                if isinstance(schema_val, dict):
                    new_schema, sc = _minify_schema_node(schema_val)
                    if sc:
                        new_decl[schema_key] = new_schema
                        decl_changed = True
            if decl_changed:
                entry_changed = True
                new_decls.append(new_decl)
            else:
                new_decls.append(decl)
        if entry_changed:
            changed = True
            new_tools.append({**entry, "functionDeclarations": new_decls})
        else:
            new_tools.append(entry)
    if not changed:
        return tools, raw_chars, raw_chars
    out_chars = len(_dumps(new_tools))
    if out_chars >= raw_chars:
        return tools, raw_chars, raw_chars
    return new_tools, raw_chars, out_chars


def minify_static_context(
    wrapper: dict[str, Any],
    *,
    min_savings_chars: int = 64,
) -> dict[str, Any]:
    """Deterministically minify static `tools` and `systemInstruction` on a request wrapper."""
    tools_saved = 0
    sys_saved = 0
    raw_total = 0
    out_total = 0

    if "tools" in wrapper:
        new_tools, t_raw, t_out = minify_tools(wrapper["tools"])
        raw_total += t_raw
        if t_raw - t_out >= min_savings_chars or (min_savings_chars == 0 and t_out < t_raw):
            wrapper["tools"] = new_tools
            tools_saved = t_raw - t_out
            out_total += t_out
        else:
            out_total += t_raw

    if "systemInstruction" in wrapper:
        new_sys, s_raw, s_out = minify_system_instruction(wrapper["systemInstruction"])
        raw_total += s_raw
        if s_raw - s_out >= min_savings_chars or (min_savings_chars == 0 and s_out < s_raw):
            wrapper["systemInstruction"] = new_sys
            sys_saved = s_raw - s_out
            out_total += s_out
        else:
            out_total += s_raw

    return {
        "minified": (tools_saved + sys_saved) > 0,
        "raw_chars": raw_total,
        "out_chars": out_total,
        "tools_saved_chars": tools_saved,
        "sys_saved_chars": sys_saved,
    }


DEFAULT_HELPER_MAX_BYTES = 3_000


def condense_helper_contents(
    contents: list[Any],
    *,
    max_bytes: int = DEFAULT_HELPER_MAX_BYTES,
    min_savings_chars: int = 1_024,
) -> tuple[list[Any], int, int]:
    """Condense oversized single-turn IDE helper prompts (e.g. sonar) while keeping head+tail."""
    if max_bytes <= 0 or len(contents) != 1 or not isinstance(contents[0], dict):
        return contents, 0, 0
    parts = contents[0].get("parts")
    if not isinstance(parts, list) or not parts:
        return contents, 0, 0

    text_indices: list[tuple[int, int]] = []
    total_text_bytes = 0
    for idx, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        if "thoughtSignature" in part or "functionCall" in part or "functionResponse" in part:
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            b = len(text.encode("utf-8"))
            text_indices.append((idx, b))
            total_text_bytes += b

    if total_text_bytes <= max_bytes or not text_indices:
        return contents, 0, 0

    new_parts = list(parts)
    raw_chars = 0
    out_chars = 0
    for idx, b in text_indices:
        if b <= 1024:
            continue
        part_budget = max(1024, int(max_bytes * (b / total_text_bytes)))
        if b <= part_budget:
            continue
        orig = parts[idx]["text"]
        res = condense(orig, max_bytes=part_budget)
        if res.condensed and len(res.text) < len(orig):
            new_parts[idx] = {**parts[idx], "text": res.text}
            raw_chars += len(orig)
            out_chars += len(res.text)

    if raw_chars - out_chars < min_savings_chars:
        return contents, 0, 0

    new_contents = [{**contents[0], "parts": new_parts}]
    return new_contents, raw_chars, out_chars
