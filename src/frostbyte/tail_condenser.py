"""TailCondenser: line selection, segment summarization, read-dedup, and prefix/reply stores."""

from __future__ import annotations

from collections import Counter, OrderedDict
import difflib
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
DEFAULT_REWRITE_BUST_RATIO = 2.5  # saved / bust_out_chars ratio (~4 warm turns break-even at 10% cached cost)
DEFAULT_TEXT_THRESHOLD = 400  # chars; shorter text turns pass through
DEFAULT_RESPONSE_BUDGET = 250  # max chars for a condensed functionResponse payload
DEFAULT_READ_RESPONSE_BUDGET = 600  # preserve more context for file-read tools to avoid re-reads
DEFAULT_CALL_ARG_BUDGET = 200  # max chars per string arg inside unsigned functionCall.args
DEFAULT_CALL_CONTENT_BUDGET = 300  # larger budget for file Content/Target/Replacement anchors
DEFAULT_CALL_ARG_TIER = "content"  # rollout tier: off | safe | content | all
DEFAULT_MODEL_CONDENSE_MIN_CHARS = 8_000
DEFAULT_MODEL_CONDENSE_BUDGET = 2_500
MODEL_CONDENSE_MARKER = "[frostbyte condensed prior reply"
COMPACT_FORMAT_VERSION = "v2.1"
DEFAULT_COMPACT_MIN_MESSAGES = 96
DEFAULT_COMPACT_MIN_CHARS = 420_000
DEFAULT_COMPACT_SUMMARY_BUDGET = 12_000
DEFAULT_COMPACT_KEEP_RECENT_TURNS = 8
_COMPACT_ACK_TEXT = "Understood. Continuing from the compacted conversation state above."
from .tool_policy import (
    CURATED_CHECK_TOOLS as _CURATED_CHECK_TOOL_NAMES,
    EAGER_RESPONSE_TOOLS as _EAGER_RESPONSE_TOOL_NAMES,
    MITM_READ_TOOLS as _READ_TOOL_NAMES,
    PRESEND_CONDENSE_MCP_TOOLS as _PRESEND_CONDENSE_MCP_TOOLS,
    PRESEND_CONDENSE_TOOLS as _PRESEND_CONDENSE_TOOL_NAMES,
    WRITE_TOOLS as _WRITE_TOOL_NAMES,
    is_curated_frostbyte_call as _is_curated_frostbyte_call,
)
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
    r"(?i)(?:\b(?:passed|failed|skipped|total|saved|summary|result|commit|diff --git)\b|^@@\s|^(?:def|class|async def)\s|(?<![A-Za-z0-9_./\\-])[A-Za-z0-9_./\\-]+\.[a-z]{1,4}:\d+)"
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
    if part.get("thoughtSignature") or part.get("thought_signature"):
        if not drop_old_thoughts or "functionCall" in part or "functionResponse" in part:
            return True
    if part.get("inlineData") is not None or part.get("fileData") is not None:
        return True
    if part.get("thought") and not drop_old_thoughts:
        return True
    fc = part.get("functionCall")
    if isinstance(fc, dict) and ("thoughtSignature" in fc or "thought_signature" in fc):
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


def _make_edit_diff_summary(
    target: str,
    replacement: str,
    *,
    budget: int,
    path_hint: str = "",
    condense_fn: Condenser | None = None,
) -> str:
    """Build a compact unified diff summary for Target/Replacement edit pairs."""
    t_lines = target.splitlines()
    r_lines = replacement.splitlines()
    diff_lines = list(
        difflib.unified_diff(
            t_lines,
            r_lines,
            fromfile=path_hint or "before",
            tofile=path_hint or "after",
            n=1,
            lineterm="",
        )
    )
    adds = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    dels = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    path_part = f" path={path_hint}" if path_hint else ""
    header = f"[frostbyte: diff{path_part} -{dels}/+{adds}L]"
    body_lines = [ln for ln in diff_lines[2:]]  # skip --- / +++ headers
    if not body_lines:
        return f"{header} (no line changes)"
    body = "\n".join(body_lines)
    max_body = max(60, budget - len(header) - 1)
    if len(body) > max_body:
        fn = condense_fn or select_key_lines
        condensed = fn(body, max_body)
        body = condensed if condensed and len(condensed) <= max_body else (body[: max_body - 1] + "…")
    return f"{header}\n{body}"


_JSON_ANOMALY_RE = re.compile(r"\b(?:error|fail(?:ed|ure)?|exception|traceback|critical|fatal|denied|timeout)\b", re.IGNORECASE)


def _compress_json_list(items: list[Any], *, head_keep: int = 3, tail_keep: int = 2, max_anomalies: int = 3) -> list[Any]:
    n = len(items)
    if n <= head_keep + tail_keep + 2:
        return items
    keep_indices: list[int] = list(range(head_keep))
    kept_set = set(keep_indices)
    anomalies_added = 0
    for idx in range(head_keep, n - tail_keep):
        if anomalies_added >= max_anomalies:
            break
        rendered = items[idx] if isinstance(items[idx], str) else json.dumps(items[idx], ensure_ascii=False, separators=(",", ":"))
        if _JSON_ANOMALY_RE.search(rendered):
            keep_indices.append(idx)
            kept_set.add(idx)
            anomalies_added += 1
    tail_start = max(head_keep, n - tail_keep)
    for idx in range(tail_start, n):
        if idx not in kept_set:
            keep_indices.append(idx)
            kept_set.add(idx)

    sample_keys: list[str] = []
    for it in items[:5]:
        if isinstance(it, dict):
            for k in it.keys():
                if str(k) not in sample_keys:
                    sample_keys.append(str(k))
                if len(sample_keys) >= 8:
                    break
        if len(sample_keys) >= 8:
            break

    out: list[Any] = []
    prev_idx = -1
    for idx in keep_indices:
        if prev_idx != -1 and idx - prev_idx > 1:
            omitted = idx - prev_idx - 1
            marker: Any = (
                {"_frostbyte_omitted": omitted, "_total_items": n, **({"_keys": sample_keys} if sample_keys else {})}
                if isinstance(items[0], dict)
                else f"... [{omitted} of {n} items omitted] ..."
            )
            out.append(marker)
        out.append(items[idx])
        prev_idx = idx
    return out


def _compress_structural_json_with_meta(resp: Any, *, budget: int) -> tuple[str | None, list[tuple[str, int]]]:
    """Compress homogeneous JSON arrays/lists in tool responses while preserving head, tail, anomalies, and truncated field counts."""
    obj: Any = resp
    if isinstance(resp, dict):
        # Unwrap common {"output": "..."} / {"result": "..."} JSON strings
        if len(resp) == 1:
            only_val = next(iter(resp.values()))
            if isinstance(only_val, str) and only_val.lstrip().startswith(("{", "[")):
                try:
                    obj = json.loads(only_val)
                except ValueError:
                    obj = resp
    elif isinstance(resp, str) and resp.lstrip().startswith(("{", "[")):
        try:
            obj = json.loads(resp)
        except ValueError:
            return None, []
    else:
        return None, []

    changed = False
    truncated_fields: list[tuple[str, int]] = []
    seen_trunc_keys: set[str] = set()

    def _walk(node: Any, depth: int = 0, key_label: str = "") -> Any:
        nonlocal changed
        if depth > 3:
            return node
        if isinstance(node, list) and len(node) >= 10:
            compressed = _compress_json_list(node)
            if len(compressed) < len(node):
                changed = True
                lbl = key_label or "items"
                if lbl not in seen_trunc_keys:
                    seen_trunc_keys.add(lbl)
                    truncated_fields.append((lbl, len(node)))
                return compressed
            return node
        if isinstance(node, dict):
            return {k: _walk(v, depth + 1, str(k)) for k, v in node.items()}
        return node

    comp_obj = _walk(obj)
    if not changed:
        return None, []
    rendered = json.dumps(comp_obj, ensure_ascii=False, separators=(",", ":"))
    raw_len = len(resp if isinstance(resp, str) else _dumps(resp))
    if len(rendered) >= int(raw_len * 0.78):
        return None, []
    if len(rendered) > budget:
        return rendered[: max(1, budget - 1)] + "…", truncated_fields
    return rendered, truncated_fields


def _compress_structural_json(resp: Any, *, budget: int) -> str | None:
    """Compress homogeneous JSON arrays/lists in tool responses while preserving head, tail, and anomalies."""
    rendered, _ = _compress_structural_json_with_meta(resp, budget=budget)
    return rendered


_TRACEBACK_ERR_SIG_RE = re.compile(
    r"(?:^(?:FAILED\b|E\s+|\w*(?:Error|Exception)\s*:|fatal:|error(?:\[[A-Z]\d+\])?:|AssertionError\b|SyntaxError\b|TypeError\b|ValueError\b|Command exited with code [1-9]|CMake Error\b)"
    r"|[^\s:]+(?::\d+(?::\d+)?|\(\d+(?:,\d+)?\))\s*:\s*(?:fatal\s+)?error\b"
    r"|\bundefined reference to\b)",
    re.IGNORECASE,
)
_TRACEBACK_FRAME_RE = re.compile(r'^\s*File "[^"]+", line \d+')


def _fold_failed_traceback(text: str, *, budget: int) -> str | None:
    """Fold verbose failed command/test tracebacks into exit status + error signatures + last frames."""
    if not text or len(text) <= budget:
        return None
    lower = text.lower()
    is_failure = (
        "traceback (most recent call last)" in lower
        or ("command exited with code " in lower and "command exited with code 0" not in lower)
        or "\nfailed " in lower
        or text.startswith("FAILED ")
    )
    if not is_failure:
        return None

    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").splitlines() if ln.strip()]
    if len(lines) < 8:
        return None

    head = lines[:2]
    frames: list[str] = []
    sigs: list[str] = []
    for ln in lines[2:]:
        if _TRACEBACK_FRAME_RE.match(ln):
            frames.append(ln.strip())
        elif _TRACEBACK_ERR_SIG_RE.match(ln.strip()):
            sigs.append(ln.strip())

    if not sigs and not frames:
        return None

    kept: list[str] = []
    seen_ln: set[str] = set()
    picked_sigs = sigs if len(sigs) <= 6 else [*sigs[:2], *sigs[-4:]]
    for ln in [*head, *frames[-2:], *picked_sigs]:
        if ln not in seen_ln:
            seen_ln.add(ln)
            kept.append(ln)
    if lines[-1] not in seen_ln and len(kept) < 10:
        kept.append(lines[-1])

    omitted = max(0, len(lines) - len(kept))
    summary = "\n".join([*head, f"... [{omitted} traceback/log lines folded] ...", *kept[len(head):]])
    if len(summary) >= int(len(text) * 0.75):
        return None
    if len(summary) > budget:
        return summary[: max(1, budget - 1)] + "…"
    return summary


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
    if (
        norm_tier == "off"
        or depth > 2
        or not isinstance(obj, dict)
        or "thoughtSignature" in obj
        or "thought_signature" in obj
    ):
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
    handled_keys: set[str] = set()
    if norm_tier == "all":
        for t_key, r_key in (("Target", "Replacement"), ("target", "replacement"), ("TargetContent", "ReplacementContent")):
            t_val = obj.get(t_key)
            r_val = obj.get(r_key)
            eff_pair_budget = max(budget, DEFAULT_CALL_CONTENT_BUDGET)
            if (
                isinstance(t_val, str)
                and isinstance(r_val, str)
                and (len(t_val) > eff_pair_budget or len(r_val) > eff_pair_budget)
            ):
                diff_summary = _make_edit_diff_summary(
                    t_val,
                    r_val,
                    budget=eff_pair_budget * 2,
                    path_hint=cur_path,
                    condense_fn=condense_fn,
                )
                stub_ref = f"[see diff summary in {r_key}]"
                if len(diff_summary) + len(stub_ref) < len(t_val) + len(r_val):
                    out[t_key] = stub_ref
                    out[r_key] = diff_summary
                    handled_keys.update({t_key, r_key})
                    changed = True
    for k, v in obj.items():
        if k in handled_keys:
            continue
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
        elif isinstance(v, list) and depth < 2:
            new_list: list[Any] = []
            list_changed = False
            for item in v:
                if isinstance(item, dict):
                    sub, sub_changed = _condense_call_args(
                        item,
                        budget=budget,
                        condense_fn=condense_fn,
                        tier=norm_tier,
                        path_hint=cur_path,
                        depth=depth + 1,
                    )
                    new_list.append(sub)
                    if sub_changed:
                        list_changed = True
                else:
                    new_list.append(item)
            if list_changed:
                out[k] = new_list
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


_NUMBERED_CODE_LINE_RE = re.compile(r"^\s*\d{1,6}[:|]\s")
_DOTNET_STACK_FRAME_RE = re.compile(r"^\s*at\s+\S+.*(?:\bin\s+.+:line\s+\d+|\()")


def _slice_structure_sensitive_output(text: str, *, budget: int) -> str | None:
    """Trim middle noise from diffs, stack traces, or line-numbered code slices without TF-IDF `[×N]` mutation."""
    if not text or len(text) <= budget or budget < 120:
        return None
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").splitlines()]
    non_empty = [ln for ln in lines if ln.strip()]
    if len(non_empty) < 6:
        return None

    sample = non_empty[:80]
    is_diff = any(ln.startswith(("diff --git ", "@@ -", "--- a/", "+++ b/")) for ln in sample)
    numbered_hits = sum(1 for ln in sample if _NUMBERED_CODE_LINE_RE.match(ln))
    is_numbered_code = text.lstrip().startswith(("Showing lines ", "### ")) or numbered_hits >= 4
    is_stack = (
        "Unhandled exception" in text
        or "Traceback (most recent call last):" in text
        or sum(1 for ln in sample if _DOTNET_STACK_FRAME_RE.match(ln)) >= 3
    )
    if not (is_diff or is_numbered_code or is_stack):
        return None

    keep_idx: set[int] = set()
    n = len(non_empty)
    # Keep head, high-signal hunk/error anchor lines, and tail in exact structural order
    for idx in range(min(3, n)):
        keep_idx.add(idx)
    for idx in range(max(0, n - 2), n):
        keep_idx.add(idx)
    for idx in range(3, max(3, n - 2)):
        ln = non_empty[idx]
        if (
            ln.startswith(("diff --git ", "@@ -", "### ", "Showing lines "))
            or _TRACEBACK_ERR_SIG_RE.match(ln.strip())
            or ":line " in ln
        ):
            keep_idx.add(idx)
            if len(keep_idx) >= 14:
                break

    ordered = sorted(keep_idx)
    assembled: list[str] = []
    used = 0
    prev_i = -1
    for idx in ordered:
        gap_line = ""
        if prev_i != -1 and idx - prev_i > 1:
            gap_line = f"... [{idx - prev_i - 1} lines omitted] ..."
        cand_ln = non_empty[idx]
        if len(cand_ln) > max(80, budget // 2):
            cand_ln = cand_ln[: max(79, budget // 2 - 1)] + "…"
        extra = len(cand_ln) + (1 if assembled else 0) + (len(gap_line) + 1 if gap_line else 0)
        if used + extra > budget:
            break
        if gap_line:
            assembled.append(gap_line)
            used += len(gap_line) + 1
        assembled.append(cand_ln)
        used += len(cand_ln) + (1 if len(assembled) > 1 else 0)
        prev_i = idx

    if prev_i < n - 1 and used + 28 <= budget:
        assembled.append(f"... [{n - 1 - prev_i} lines omitted] ...")
    result = "\n".join(assembled)
    if not result or len(result) > budget:
        return result[: max(1, budget - 1)] + "…" if result else None
    return result


def _append_mitm_truncation_signal(
    condensed: str,
    *,
    budget: int,
    truncated_fields: list[tuple[str, int]] | None = None,
) -> tuple[str, str]:
    """Attach a concise proximity reminder / field truncation signal strictly within `budget`."""
    trunc_desc = ""
    if truncated_fields:
        trunc_desc = ", ".join(f"{k} ({n})" for k, n in truncated_fields[:4])
        note = f"\ntruncated: {trunc_desc} — jangan dijadikan bukti exhaustive sebelum dibaca penuh."
    elif "baca baris asli" in condensed.lower() or "truncated:" in condensed.lower():
        return condensed, ""
    else:
        note = "\n(ringkasan; baca baris asli sebelum edit atau klaim pasti)"

    if budget < len(note) + 60:
        return condensed, trunc_desc
    if len(condensed) > budget:
        # Respect custom condense_fn outputs that intentionally exceed budget (e.g. low-reduction ratio gates)
        return condensed, trunc_desc
    if len(condensed) + len(note) <= budget:
        return condensed + note, trunc_desc
    body_cap = max(40, budget - len(note) - 1)
    trimmed = condensed[:body_cap].rstrip() + "…"
    return trimmed + note, trunc_desc


def _is_protected_summary_text(text: str) -> bool:
    """Return True for pinned post-compact / epoch-memory / continuity summary text that must stay verbatim."""
    from frostbyte.epoch_memory import has_injected_epoch_memory
    from frostbyte.post_compact_continuity import has_injected_continuity_bundle

    if (
        has_injected_continuity_bundle(text)
        or has_injected_epoch_memory(text)
        or "<CONTEXT_SUMMARY>" in text
    ):
        return True
    low = text[:600].lower()
    return (
        "# resuming from a compaction" in low
        or "this summary was generated at " in low
        or "summary of the conversation history that has been truncated" in low
    )


def _summarize_part(
    part: dict[str, Any],
    *,
    text_threshold: int,
    response_budget: int,
    condense_fn: Condenser,
    call_arg_budget: int = DEFAULT_CALL_ARG_BUDGET,
    call_arg_tier: str = DEFAULT_CALL_ARG_TIER,
) -> dict[str, Any]:
    if part.get("thought") or _has_thought_signature(part):
        return part
    if part.get("inlineData") is not None or part.get("fileData") is not None:
        return part

    if part.get("functionCall") is not None:
        if call_arg_budget <= 0 or (call_arg_tier or "off").strip().lower() == "off":
            return part
        fc = part["functionCall"]
        if not isinstance(fc, dict) or "thoughtSignature" in fc or "thought_signature" in fc:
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
        condensed: str | None = None
        truncated_fields: list[tuple[str, int]] = []
        note_allowance = 62 if budget >= 160 else 0
        inner_budget = max(80, budget - note_allowance) if note_allowance else budget
        if name not in _READ_TOOL_NAMES:
            condensed, truncated_fields = _compress_structural_json_with_meta(resp, budget=inner_budget)
            if condensed is None:
                condensed = _fold_failed_traceback(rendered, budget=inner_budget)
        if condensed is None:
            condensed = _slice_structure_sensitive_output(rendered, budget=inner_budget)
        if condensed is None:
            condensed = condense_fn(rendered, inner_budget)
        if not condensed:
            condensed = rendered[: max(1, inner_budget - 1)] + "…"
        condensed, trunc_desc = _append_mitm_truncation_signal(
            condensed,
            budget=budget,
            truncated_fields=truncated_fields,
        )
        if len(condensed) >= len(raw_rendered):
            return part
        summary_payload: dict[str, Any] = {
            "frostbyte_mitm_summary": True,
            "original_bytes": len(raw_rendered.encode("utf-8")),
            "output": condensed,
        }
        if trunc_desc:
            summary_payload["truncated"] = trunc_desc
        fr["response"] = summary_payload
        return {"functionResponse": fr}

    text = part.get("text")
    if (
        isinstance(text, str)
        and len(text) > text_threshold
        and "<SYSTEM_MESSAGE>" not in text
        and "<USER_REQUEST>" not in text
        and not _is_protected_summary_text(text)
    ):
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
_SLICE_HEADER_RE = re.compile(r"### [^\r\n\"]+?:(\d+)-(\d+) \(of \d+\+?\)")
_SLICE_FULL_FILE_RE = re.compile(r"### [^\r\n\"]+?:1-(\d+) \(of (\d+)\)(?:(?:\\r)?\\n|\r?\n)")
_NON_VERBATIM_SLICE_HDR_RE = re.compile(
    r"### [^\r\n\"]+ \((?:query|skeleton|outline|signatures)\)(?:(?:\\r)?\\n|\r?\n)"
)
_PLAIN_LINE_RANGE_RE = re.compile(r"^(\d+):(\d+)$")
_MODE_TAG_RE = re.compile(r"(?:^|[|;])(?:skeleton=1|outline=1|sigs=1|body=0|q=)")
_VERBATIM_SECTION_HDR_RE = re.compile(
    r"(?:^|\r?\n)### ([^\r\n]+?):(\d+)-(\d+) \(of (\d+)\)\r?\n"
)
_ANY_SECTION_HDR_RE = re.compile(r"(?:^|\r?\n)### [^\r\n]+")
_PARTIAL_OR_STUB_MARKERS = (
    "[PARTIAL:",
    "[PARTIAL discovery:",
    "[PARTIAL]",
    "[frostbyte: remaining slices omitted",
    "[frostbyte: output capped at",
)
_NON_VERBATIM_VIEW_MARKERS = (
    "[SKELETON",
    "[OUTLINE",
    "[frostbyte signatures:",
    "NAVIGATION ONLY",
    "[query=",
    "[no sections matching query=",
    "[no lines matching query=",
)


def _parse_plain_line_range(rng: str) -> tuple[int, int] | None:
    m = _PLAIN_LINE_RANGE_RE.match(rng or "")
    if not m:
        return None
    s_ln, e_ln = int(m.group(1)), int(m.group(2))
    return (s_ln, e_ln) if (s_ln >= 1 and e_ln >= s_ln) else None


def _is_mode_tagged_rng(rng: str) -> bool:
    return bool(rng and _MODE_TAG_RE.search(rng))


def _find_covering_range(ranges: list[tuple[int, int, Any]], start: int, end: int) -> Any:
    for rs, re_, ref in ranges:
        if rs <= start and end <= re_:
            return ref
    return None


def _unwrap_read_text(resp: Any, resp_rendered: str) -> str:
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        for key in ("output", "text", "result", "content"):
            val = resp.get(key)
            if isinstance(val, str):
                return val
            if key == "content" and isinstance(val, list):
                chunks = [it.get("text", "") for it in val if isinstance(it, dict) and isinstance(it.get("text"), str)]
                if chunks:
                    return "\n".join(chunks)
            if key == "result" and isinstance(val, dict):
                nested = _unwrap_read_text(val, "")
                if nested:
                    return nested
    return resp_rendered


def _extract_verbatim_slice_sections(resp: Any, resp_rendered: str) -> list[tuple[str, int, int, int]]:
    text = _unwrap_read_text(resp, resp_rendered)
    if not text or "### " not in text:
        return []
    matches = list(_VERBATIM_SECTION_HDR_RE.finditer(text))
    if not matches:
        return []
    all_hdr_starts = [m.start() for m in _ANY_SECTION_HDR_RE.finditer(text)]
    out: list[tuple[str, int, int, int]] = []
    for m in matches:
        raw_path = m.group(1).strip()
        s_ln, e_ln, t_ln = int(m.group(2)), int(m.group(3)), int(m.group(4))
        if not raw_path or s_ln < 1 or e_ln < s_ln or t_ln <= 0:
            continue
        body_end = next((hs for hs in all_hdr_starts if hs > m.start()), len(text))
        body = text[m.end():body_end]
        if any(mk in body for mk in _PARTIAL_OR_STUB_MARKERS) or any(mk in body for mk in _NON_VERBATIM_VIEW_MARKERS):
            continue
        norm = _norm_dedup_path(raw_path)
        if norm:
            out.append((norm, s_ln, e_ln, t_ln))
    return out


def _is_confirmed_full_slice_response(resp_rendered: str) -> bool:
    """Return True when a single-file verbatim fb_read_slices response confirms lines 1..EOF."""
    if not resp_rendered or "\n### " in resp_rendered or "\\n### " in resp_rendered:
        return False
    m = _SLICE_FULL_FILE_RE.search(resp_rendered[:320])
    if not m:
        return False
    end_ln = int(m.group(1))
    total_ln = int(m.group(2))
    return total_ln > 0 and end_ln >= total_ln


def _parse_pos_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


def _norm_dedup_path(raw_path: str) -> str:
    p = raw_path.strip().strip("`'\"").replace("\\", "/")
    while "//" in p and not p.startswith("//"):
        p = p.replace("//", "/")
    if p.startswith("./"):
        p = p[2:]
    if len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        p = p.lower()
    return p


def _extract_slice_request_items(args: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Extract [(norm_path, raw_path, rng_tok), ...] for all path-based items in fb_read_slices."""
    reqs = args.get("requests")
    if not isinstance(reqs, list) and isinstance(args.get("Arguments"), dict):
        reqs = args["Arguments"].get("requests")
    if not isinstance(reqs, list) or not reqs:
        return []
    items: list[tuple[str, str, str]] = []
    for item in reqs:
        if not isinstance(item, dict):
            return []
        p = ""
        for pk in ("Path", "path", "TargetFile", "AbsolutePath", "file", "file_path"):
            pv = item.get(pk)
            if isinstance(pv, str) and pv.strip():
                p = pv.strip()
                break
        if not p:
            return []
        norm = _norm_dedup_path(p)
        s_int = _parse_pos_int(item.get("start_line") if item.get("start_line") is not None else item.get("StartLine"))
        e_int = _parse_pos_int(item.get("end_line") if item.get("end_line") is not None else item.get("EndLine"))
        s_str = str(s_int) if s_int is not None else ""
        e_str = str(e_int) if e_int is not None else ""
        sym = str(item.get("symbol") or "").strip()
        want_outline = bool(item.get("outline", False))
        want_skeleton = bool(item.get("skeleton", False))
        sigs_only = bool(item.get("signatures_only", False))
        want_bundle = bool(item.get("bundle", False))
        include_info = bool(item.get("include_info", False))
        include_body = item.get("include_body")
        raw_depth = item.get("depth")
        try:
            sym_depth: int | None = max(0, int(raw_depth)) if raw_depth is not None and not isinstance(raw_depth, bool) else None
        except (TypeError, ValueError):
            sym_depth = None
        slice_query = str(item.get("query") or "").strip()
        sym_off = _parse_pos_int(item.get("offset"))
        sym_lim = _parse_pos_int(item.get("limit"))
        mode_parts: list[str] = []
        if sym:
            mode_parts.append(f"sym={sym}")
        if want_outline:
            mode_parts.append("outline=1")
        if want_skeleton:
            mode_parts.append("skeleton=1")
        if sigs_only:
            mode_parts.append("sigs=1")
        if include_body is False:
            mode_parts.append("body=0")
        if include_info:
            mode_parts.append("info=1")
        if sym_depth is not None:
            mode_parts.append(f"depth={sym_depth}")
        if want_bundle:
            mode_parts.append("bundle=1")
        if slice_query:
            if len(slice_query) > 48:
                q_hash = hashlib.sha256(slice_query.encode("utf-8", errors="replace")).hexdigest()[:8]
                mode_parts.append(f"q={slice_query[:36]}#{q_hash}")
            else:
                mode_parts.append(f"q={slice_query}")
        if sym_off is not None and sym_off > 0:
            mode_parts.append(f"off={sym_off}")
        if sym_lim is not None and sym_lim > 0:
            mode_parts.append(f"lim={sym_lim}")
        if mode_parts:
            mode_tag = ";".join(mode_parts)
            rng_tok = f"{s_str}:{e_str}|{mode_tag}" if (s_str or e_str) else mode_tag
        else:
            s_eff = s_int if (s_int is not None and s_int >= 1) else 1
            e_eff = max(s_eff, e_int if (e_int is not None and e_int >= 1) else (s_eff + 120))
            rng_tok = f"{s_eff}:{e_eff}"
        items.append((norm, p, rng_tok))
    return items


def _extract_single_slice_request(args: dict[str, Any]) -> tuple[str, str]:
    """Extract (path, range) for fb_read_slices when all requests target a single file path."""
    items = _extract_slice_request_items(args)
    if not items or len({norm for norm, _, _ in items}) != 1:
        return "", ""
    return items[0][1], ",".join(rng for _, _, rng in items)


def _extract_read_range_from_args(args: dict[str, Any]) -> str:
    if "offset" in args or "limit" in args:
        return f"sqz:{args.get('offset')}:{args.get('limit')}"
    byte_off = args.get("ByteOffset") if args.get("ByteOffset") is not None else args.get("byte_offset")
    byte_lim = args.get("ByteLimit") if args.get("ByteLimit") is not None else args.get("byte_limit")
    if byte_off is not None or byte_lim is not None:
        return f"bytes:{byte_off}:{byte_lim}"
    qname = str(args.get("qualified_name") or "").strip()
    if qname:
        return f"qname={qname}"
    start = _parse_pos_int(args.get("StartLine") if args.get("StartLine") is not None else args.get("start_line"))
    end = _parse_pos_int(args.get("EndLine") if args.get("EndLine") is not None else args.get("end_line"))
    s_str = str(start) if start is not None else ""
    e_str = str(end) if end is not None else ""
    if not s_str and not e_str:
        _, slice_rng = _extract_single_slice_request(args)
        if slice_rng:
            return slice_rng
    return f"{s_str}:{e_str}"


def _extract_read_meta_from_response(resp: Any) -> tuple[str, str]:
    raw_path = ""
    rng = ""
    if isinstance(resp, dict):
        raw_path = _extract_path_from_args(resp)
        r_start = _parse_pos_int(resp.get("start_line") if resp.get("start_line") is not None else resp.get("StartLine"))
        r_end = _parse_pos_int(resp.get("end_line") if resp.get("end_line") is not None else resp.get("EndLine"))
        if r_start is not None or r_end is not None:
            rng = f"{r_start if r_start is not None else ''}:{r_end if r_end is not None else ''}"
        for key in ("output", "content", "result", "text"):
            val = resp.get(key)
            if isinstance(val, str):
                if not rng:
                    m = _SHOWING_LINES_RE.search(val[:240])
                    if m:
                        rng = f"{m.group(1)}:{m.group(2)}"
                    else:
                        ms = _SLICE_HEADER_RE.search(val[:240])
                        if ms and val.count("\n### ") == 0:
                            rng = f"{ms.group(1)}:{ms.group(2)}"
                break
    elif isinstance(resp, str):
        m = _SHOWING_LINES_RE.search(resp[:240])
        if m:
            rng = f"{m.group(1)}:{m.group(2)}"
        else:
            ms = _SLICE_HEADER_RE.search(resp[:240])
            if ms and resp.count("\n### ") == 0:
                rng = f"{ms.group(1)}:{ms.group(2)}"
    return raw_path, rng


_ERROR_STATUS_WORDS = frozenset({"error", "failed", "failure", "err", "denied", "not_found", "timeout"})
_READ_ERROR_TEXT_PREFIX_RE = re.compile(
    r"(?i)^\s*(?:"
    r"encountered error in tool execution:"
    r"|error\s+(?:executing|running|calling)\s+tool\b"
    r"|error\s+reading\s+file\b"
    r"|failed\s+to\s+read\s+file\b"
    r"|tool\s+execution\s+failed\b"
    r"|file\s+does\s+not\s+exist\b"
    r"|no\s+such\s+file\s+or\s+directory\b"
    r")"
)
_ARCHIVED_CTX_MARKER = "[frostbyte: archived in ContextStore"


def _dict_has_read_error(d: dict[str, Any]) -> bool:
    if d.get("error") or d.get("is_error") or d.get("isError"):
        return True
    if d.get("ok") is False or d.get("success") is False:
        return True
    for sk in ("status", "status_code", "statusCode", "http_status", "httpStatus"):
        sv = d.get(sk)
        if isinstance(sv, (int, float)) and not isinstance(sv, bool) and sv >= 400:
            return True
        if isinstance(sv, str):
            s_low = sv.strip().lower()
            if s_low in _ERROR_STATUS_WORDS:
                return True
            if s_low.isdigit() and int(s_low) >= 400:
                return True
    for ck in ("error_code", "errorCode"):
        cv = d.get(ck)
        if cv not in (None, "", 0, False):
            return True
    code_val = d.get("code")
    if isinstance(code_val, (int, float)) and not isinstance(code_val, bool) and code_val >= 400:
        return True
    res = d.get("result")
    if isinstance(res, dict) and _dict_has_read_error(res):
        return True
    return False


def _is_error_read_response(resp: Any) -> bool:
    """Return True when a read-tool functionResponse represents an error/failure."""
    if resp is None:
        return True
    if isinstance(resp, str):
        return (not resp.strip()) or bool(_READ_ERROR_TEXT_PREFIX_RE.match(resp[:240]))
    if isinstance(resp, list):
        if not resp:
            return True
        for item in resp:
            if isinstance(item, dict):
                if _dict_has_read_error(item):
                    return True
                txt = item.get("text")
                if isinstance(txt, str) and _READ_ERROR_TEXT_PREFIX_RE.match(txt[:240]):
                    return True
            elif isinstance(item, str) and _READ_ERROR_TEXT_PREFIX_RE.match(item[:240]):
                return True
        return False
    if isinstance(resp, dict):
        if _dict_has_read_error(resp):
            return True
        for tk in ("output", "content", "text", "message", "detail"):
            val = resp.get(tk)
            if isinstance(val, str) and _READ_ERROR_TEXT_PREFIX_RE.match(val[:240]):
                return True
            if tk == "content" and isinstance(val, list):
                for item in val:
                    if isinstance(item, dict):
                        if _dict_has_read_error(item):
                            return True
                        txt = item.get("text")
                        if isinstance(txt, str) and _READ_ERROR_TEXT_PREFIX_RE.match(txt[:240]):
                            return True
        return False
    return False


def _is_partial_or_stub_read(resp: Any, resp_rendered: str) -> bool:
    """Return True if a read response is partial, truncated, archived, or already a stub."""
    if isinstance(resp, dict):
        for flag in ("frostbyte_mitm_summary", "frostbyte_mitm_dedup", "frostbyte_externalized", "frostbyte_arg_vault", "partial"):
            if resp.get(flag):
                return True
        nested = resp.get("result")
        if isinstance(nested, dict):
            for flag in ("frostbyte_mitm_summary", "frostbyte_mitm_dedup", "frostbyte_externalized", "frostbyte_arg_vault", "partial"):
                if nested.get(flag):
                    return True
    if _ARCHIVED_CTX_MARKER in resp_rendered:
        return True
    return any(marker in resp_rendered for marker in _PARTIAL_OR_STUB_MARKERS)


def _is_non_verbatim_read_summary(resp: Any, resp_rendered: str) -> bool:
    """Return True if a read response is an archived/condensed/partial/filtered view rather than full verbatim text."""
    if _is_partial_or_stub_read(resp, resp_rendered):
        return True
    if any(marker in resp_rendered for marker in _NON_VERBATIM_VIEW_MARKERS):
        return True
    return bool(_NON_VERBATIM_SLICE_HDR_RE.search(resp_rendered))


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
    slice_path, _ = _extract_single_slice_request(args)
    if slice_path:
        return slice_path
    return ""


def _is_dry_run_edit(args: dict[str, Any]) -> bool:
    """Return True if an edit/batch_replace call has dry_run enabled at top-level or nested."""
    if bool(args.get("dry_run")):
        return True
    br = args.get("batch_replace")
    if isinstance(br, dict) and bool(br.get("dry_run")):
        return True
    inner = args.get("Arguments")
    if isinstance(inner, dict):
        if bool(inner.get("dry_run")):
            return True
        inner_br = inner.get("batch_replace")
        if isinstance(inner_br, dict) and bool(inner_br.get("dry_run")):
            return True
    return False


def _is_batch_replace_write(args: dict[str, Any]) -> bool:
    """Return True if args represents a non-dry-run fb_apply_edits batch_replace call."""
    if _is_dry_run_edit(args):
        return False
    br = args.get("batch_replace")
    if not isinstance(br, dict) and isinstance(args.get("Arguments"), dict):
        br = args["Arguments"].get("batch_replace")
    return isinstance(br, dict) and bool(br)


def _extract_write_paths_from_args(args: dict[str, Any]) -> list[str]:
    """Return all file paths targeted by a write/edit tool call (including fb_apply_edits)."""
    out: list[str] = []
    seen: set[str] = set()
    single = _extract_path_from_args(args)
    if single:
        seen.add(single)
        out.append(single)
    edits = args.get("edits")
    if not isinstance(edits, list) and isinstance(args.get("Arguments"), dict):
        edits = args["Arguments"].get("edits")
    if isinstance(edits, list):
        for item in edits:
            if not isinstance(item, dict):
                continue
            p = _extract_path_from_args(item)
            if p and p not in seen:
                seen.add(p)
                out.append(p)
    return out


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
    pending_by_id: dict[str, tuple[str, str, str, str, list[tuple[str, str, str]]]] = {}
    pending_by_name: dict[str, list[Any]] = {}
    pending_write_by_id: dict[str, list[dict[str, Any]]] = {}
    pending_write_by_name: dict[str, list[list[dict[str, Any]]]] = {}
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
            if part.get("thought"):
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
                    slice_items = _extract_slice_request_items(eff_args) if eff_name == "fb_read_slices" else []
                    fc_id = fc.get("id")
                    meta = (eff_name, norm_path, raw_path, rng, slice_items)
                    if isinstance(fc_id, str) and fc_id:
                        pending_by_id[fc_id] = meta
                    else:
                        pending_by_name.setdefault(fc_name, []).append((norm_path, raw_path, rng, slice_items))
                else:
                    is_dry_run = _is_dry_run_edit(eff_args)
                    w_evs: list[dict[str, Any]] = []
                    if eff_name in _WRITE_TOOL_NAMES and not is_dry_run:
                        for wp in _extract_write_paths_from_args(eff_args):
                            wn = _norm_dedup_path(wp)
                            if wn:
                                ev = {
                                    "kind": "write",
                                    "m_idx": m_idx,
                                    "p_idx": p_idx,
                                    "norm_path": wn,
                                    "raw_path": wp,
                                    "failed": False,
                                }
                                events.append(ev)
                                w_evs.append(ev)
                        if w_evs:
                            fc_id = fc.get("id")
                            if isinstance(fc_id, str) and fc_id:
                                pending_write_by_id[fc_id] = w_evs
                            elif fc_name != "call_mcp_tool":
                                pending_write_by_name.setdefault(fc_name, []).append(w_evs)
                    if fc_name == "call_mcp_tool":
                        fc_id = fc.get("id")
                        if not (isinstance(fc_id, str) and fc_id):
                            pending_by_name.setdefault(fc_name, []).append(("__write__", w_evs) if w_evs else None)
                continue

            fr = part.get("functionResponse")
            if isinstance(fr, dict):
                fr_name = str(fr.get("name", ""))
                fr_id = fr.get("id")
                resp = fr.get("response")
                # Cancel pending write events if the write tool returned an error,
                # so failed edits never supersede earlier reads needed to retry.
                matched_writes: list[dict[str, Any]] | None = None
                if isinstance(fr_id, str) and fr_id and fr_id in pending_write_by_id:
                    matched_writes = pending_write_by_id.pop(fr_id)
                elif fr_name in _WRITE_TOOL_NAMES and pending_write_by_name.get(fr_name):
                    matched_writes = pending_write_by_name[fr_name].pop(0)
                if matched_writes is not None:
                    if _is_error_read_response(resp):
                        for wev in matched_writes:
                            wev["failed"] = True
                    continue
                is_mcp_read = fr_name == "call_mcp_tool" and (
                    (isinstance(fr_id, str) and fr_id in pending_by_id)
                    or bool(pending_by_name.get("call_mcp_tool"))
                )
                if fr_name not in _READ_TOOL_NAMES and not is_mcp_read:
                    continue
                norm_path = ""
                raw_path = ""
                rng = ":"
                eff_fr_name = fr_name
                slice_items: list[tuple[str, str, str]] = []
                if isinstance(fr_id, str) and fr_id and fr_id in pending_by_id:
                    eff_fr_name, norm_path, raw_path, rng, slice_items = pending_by_id.pop(fr_id)
                elif pending_by_name.get(fr_name):
                    item = pending_by_name[fr_name].pop(0)
                    if item is None:
                        continue
                    if isinstance(item, tuple) and len(item) == 2 and item[0] == "__write__":
                        if _is_error_read_response(resp):
                            for wev in item[1]:
                                wev["failed"] = True
                        continue
                    norm_path, raw_path, rng, slice_items = item
                elif fr_name == "call_mcp_tool":
                    continue
                if _is_error_read_response(resp):
                    continue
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
                        "eff_name": eff_fr_name,
                        "norm_path": norm_path,
                        "raw_path": raw_path or fr_name,
                        "rng": rng or ":",
                        "slice_items": slice_items,
                        "verbatim_sections": _extract_verbatim_slice_sections(resp, raw_rendered),
                        "sha": sha16,
                        "raw_len": len(raw_rendered),
                        "raw_bytes": len(raw_rendered.encode("utf-8")),
                        "partial_or_stub": _is_partial_or_stub_read(resp, raw_rendered),
                        "non_verbatim": _is_non_verbatim_read_summary(resp, raw_rendered),
                        "confirmed_full": _is_confirmed_full_slice_response(raw_rendered),
                    }
                )
                continue

            if part.get("thoughtSignature") or part.get("thought_signature"):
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
    latest_ranges_by_path: dict[str, list[tuple[int, int, int]]] = {}
    latest_read_by_sha: dict[str, int] = {}
    latest_block_by_sha: dict[str, int] = {}

    def _ref(ev: dict[str, Any]) -> int:
        if label_unit == "part":
            return ev["p_idx"] + 1
        return msg_offset + ev["m_idx"] + 1

    def _later_anchor_for_item(item_norm: str, item_rng: str) -> int | None:
        allow_full = "bundle=1" not in item_rng
        pr = _parse_plain_line_range(item_rng) if allow_full else None
        for cand in (
            latest_write_by_path.get(item_norm),
            latest_full_read_by_path.get(item_norm) if allow_full else None,
            latest_read_by_path_rng.get((item_norm, item_rng)),
            _find_covering_range(latest_ranges_by_path.get(item_norm, []), pr[0], pr[1]) if pr is not None else None,
        ):
            if cand is not None:
                return cand
        return None

    for ev in reversed(events):
        kind = ev["kind"]
        ref_num = _ref(ev)
        norm_path = ev["norm_path"]

        if kind == "write":
            if not ev.get("failed"):
                latest_write_by_path.setdefault(norm_path, ref_num)
            continue

        if kind == "read":
            later_ref: int | None = None
            slice_items = ev.get("slice_items") or []
            if norm_path:
                later_ref = _later_anchor_for_item(norm_path, ev["rng"]) or latest_read_by_sha.get(ev["sha"])
            elif slice_items:
                item_refs = [_later_anchor_for_item(inorm, irng) for inorm, _iraw, irng in slice_items]
                if item_refs and all(r is not None for r in item_refs):
                    later_ref = max(r for r in item_refs if r is not None)
                else:
                    later_ref = latest_read_by_sha.get(ev["sha"])
            else:
                later_ref = latest_read_by_sha.get(ev["sha"])

            if later_ref is not None and ev["raw_len"] > _DEDUP_MIN_CHARS:
                if norm_path or not slice_items:
                    label = _basename_hint(ev["raw_path"]) or ev["raw_path"]
                else:
                    label = ", ".join(f"{_basename_hint(iraw) or iraw}:{irng}" for _inorm, iraw, irng in slice_items[:3])
                    if len(slice_items) > 3:
                        label += f" (+{len(slice_items) - 3})"
                resp_targets[(ev["m_idx"], ev["p_idx"])] = (label, f"{label_unit} #{later_ref}", ev["raw_bytes"])

            if norm_path:
                if not ev.get("non_verbatim"):
                    latest_read_by_path_rng.setdefault((norm_path, ev["rng"]), ref_num)
                    if (ev["rng"] == ":" or ev.get("confirmed_full")) and ev.get("eff_name") != "get_code_snippet":
                        latest_full_read_by_path.setdefault(norm_path, ref_num)
                    sections = ev.get("verbatim_sections") or []
                    if sections:
                        for snorm, ss, se, stot in sections:
                            latest_ranges_by_path.setdefault(snorm, []).append((ss, se, ref_num))
                            if ss == 1 and se >= stot and stot > 0 and ev.get("eff_name") != "get_code_snippet":
                                latest_full_read_by_path.setdefault(snorm, ref_num)
                    else:
                        pr = _parse_plain_line_range(ev["rng"])
                        if pr is not None and "bundle=1" not in ev["rng"]:
                            latest_ranges_by_path.setdefault(norm_path, []).append((pr[0], pr[1], ref_num))
                elif not ev.get("partial_or_stub") and _is_mode_tagged_rng(ev["rng"]):
                    latest_read_by_path_rng.setdefault((norm_path, ev["rng"]), ref_num)
            else:
                for snorm, ss, se, stot in ev.get("verbatim_sections") or []:
                    latest_ranges_by_path.setdefault(snorm, []).append((ss, se, ref_num))
                    if ss == 1 and se >= stot and stot > 0 and ev.get("eff_name") != "get_code_snippet":
                        latest_full_read_by_path.setdefault(snorm, ref_num)
                if slice_items and not ev.get("partial_or_stub"):
                    for inorm, _iraw, irng in slice_items:
                        if not ev.get("non_verbatim") or _is_mode_tagged_rng(irng):
                            latest_read_by_path_rng.setdefault((inorm, irng), ref_num)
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
                and not _has_thought_signature(cur_part)
                and isinstance(cur_part.get("text"), str)
                and not _is_protected_summary_text(cur_part["text"])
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
        created_at: float | None = None,
    ) -> None:
        existing = self._data.get(prefix_hash)
        if existing is not None and existing.get("len") == length and existing.get("messages") == messages:
            if created_at is not None and not existing.get("created_at"):
                existing["created_at"] = float(created_at)
                self._entry_json[prefix_hash] = _dumps(existing)
            return
        entry: dict[str, Any] = {
            "hash": prefix_hash,
            "len": length,
            "messages": messages,
            "raw_chars": raw_chars,
            "out_chars": out_chars,
        }
        if created_at is not None:
            entry["created_at"] = float(created_at)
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


_VAULT_ARG_KEYS = frozenset(
    {
        "content",
        "codecontent",
        "target",
        "replacement",
        "targetcontent",
        "replacementcontent",
        "code",
        "commandline",
        "command",
    }
)
_SKIP_FROZEN_RESP_TOOLS = frozenset(
    {
        "fb_read_slices",
        "fb_search",
        "fb_batch_search",
        "fb_stats",
        "ctx_search",
        "ctx_execute",
        "ctx_batch",
        "get_code_snippet",
        "search_graph",
        "query_graph",
        "trace_path",
        "get_file_outline",
    }
)
_READ_SLICE_TOOLS = frozenset({"read_file", "view_file"})


def _archive_text_value(
    context_store: Any,
    *,
    label: str,
    text: str,
    kind: str,
    path_hint: str = "",
) -> str:
    preview = " ".join(text[:120].split())
    p_part = f" path={path_hint}" if path_hint else ""
    if context_store is not None:
        try:
            res = context_store.index_text(label, text, source_type="auto")
            sid = int(getattr(res, "source_id", 0) or 0)
            if sid > 0:
                return (
                    f"[frostbyte: archived in ContextStore source_id={sid} ({len(text)} chars, {kind})"
                    f"{p_part}; read via fb_read_slices]"
                )
        except Exception:
            pass
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"[frostbyte: arg vaulted sha={digest} ({len(text)} chars, {kind}){p_part} preview={preview!r}]"


def _fr_has_error(resp: Any) -> bool:
    if isinstance(resp, dict):
        if resp.get("isError") or resp.get("error") or resp.get("ok") is False:
            return True
        txt = resp.get("output") or resp.get("content") or resp.get("result") or ""
        if isinstance(txt, str) and (
            "Encountered error in tool execution:" in txt
            or re.search(r"Command exited with code\s+[1-9]\d*", txt)
        ):
            return True
    elif isinstance(resp, str) and "Encountered error in tool execution:" in resp:
        return True
    return False


def _meets_vault_savings(orig_len: int, stub_len: int, eff_min: int) -> bool:
    if orig_len <= 0 or stub_len >= orig_len:
        return False
    min_saved = 800 if eff_min >= 1500 else max(300, eff_min // 2)
    return (orig_len - stub_len) >= min_saved and stub_len < int(orig_len * 0.35)


def _extract_path_hint(args: dict[str, Any], default: str = "") -> str:
    for pk in ("Path", "AbsolutePath", "TargetFile", "path", "file"):
        pv = args.get(pk)
        if isinstance(pv, str) and pv.strip() and len(pv) <= 300:
            return _basename_hint(pv.strip())
    return default


def _archive_arg_dict(
    args: dict[str, Any],
    *,
    fc_name: str,
    context_store: Any,
    eff_min: int,
    parent_path_hint: str = "",
    allow_nested_arguments: bool = True,
) -> tuple[dict[str, Any], int, int, bool]:
    """Archive oversized string/edits fields in an args dict (including call_mcp_tool Arguments)."""
    path_hint = _extract_path_hint(args, parent_path_hint)
    if allow_nested_arguments and isinstance(args.get("Arguments"), dict) and not path_hint:
        path_hint = _extract_path_hint(args["Arguments"], "")
    new_args: dict[str, Any] = {}
    archived_count = 0
    saved_chars = 0
    args_changed = False

    for ak, av in args.items():
        if (
            ak.lower() in _VAULT_ARG_KEYS
            and isinstance(av, str)
            and len(av) >= eff_min
            and not av.startswith("[frostbyte:")
        ):
            stub = _archive_text_value(
                context_store,
                label=f"arg:{fc_name}:{path_hint or ak}",
                text=av,
                kind=f"{fc_name}.{ak}",
                path_hint=path_hint,
            )
            if _meets_vault_savings(len(av), len(stub), eff_min):
                new_args[ak] = stub
                archived_count += 1
                saved_chars += len(av) - len(stub)
                args_changed = True
                continue
        elif ak.lower() == "edits" and isinstance(av, list):
            new_edits: list[Any] = []
            edits_changed = False
            for item in av:
                if not isinstance(item, dict):
                    new_edits.append(item)
                    continue
                new_item = dict(item)
                epath = str(item.get("path") or item.get("Path") or path_hint or "")
                for ek in ("Target", "Replacement", "target", "replacement"):
                    ev = item.get(ek)
                    if (
                        isinstance(ev, str)
                        and len(ev) >= eff_min
                        and not ev.startswith("[frostbyte:")
                    ):
                        stub = _archive_text_value(
                            context_store,
                            label=f"arg:{fc_name}:{epath or ek}",
                            text=ev,
                            kind=f"{fc_name}.{ek}",
                            path_hint=_basename_hint(epath) if epath else "",
                        )
                        if _meets_vault_savings(len(ev), len(stub), eff_min):
                            new_item[ek] = stub
                            archived_count += 1
                            saved_chars += len(ev) - len(stub)
                            edits_changed = True
                new_edits.append(new_item)
            if edits_changed:
                new_args[ak] = new_edits
                args_changed = True
                continue
        elif allow_nested_arguments and ak == "Arguments" and isinstance(av, dict):
            sub_name = str(args.get("ToolName") or fc_name)
            sub_args, sub_cnt, sub_saved, sub_changed = _archive_arg_dict(
                av,
                fc_name=sub_name,
                context_store=context_store,
                eff_min=eff_min,
                parent_path_hint=path_hint,
                allow_nested_arguments=False,
            )
            if sub_changed:
                new_args[ak] = sub_args
                archived_count += sub_cnt
                saved_chars += sub_saved
                args_changed = True
                continue
        new_args[ak] = av

    return new_args, archived_count, saved_chars, args_changed


def archive_frozen_tool_args(
    messages: list[Any],
    *,
    context_store: Any = None,
    min_chars: int = 1500,
    keep_tail_msgs: int = 32,
    total_messages: int = 0,
    msg_offset: int = 0,
) -> tuple[list[Any], int, int]:
    """FrostShield :: Arg Vault — archive oversized frozen tool args & responses to ContextStore.

    Designed to run ONCE when a prefix segment is frozen into ``FrozenPrefixStore``.
    Never touches signed Gemini functionCall parts (``thoughtSignature``), failed/unpaired
    tool calls, or active tail messages.
    Returns ``(out_messages, archived_count, saved_chars)``.
    """
    eff_min = max(400, int(min_chars))
    eff_keep = max(8, int(keep_tail_msgs))
    out_messages: list[Any] = []
    archived_count = 0
    saved_chars = 0

    # Pair functionCall -> functionResponse across the segment so errored or unpaired calls stay verbatim
    pending_by_id: dict[str, tuple[int, int]] = {}
    pending_by_name: dict[str, list[tuple[int, int]]] = {}
    fc_has_ok_response: dict[tuple[int, int], bool] = {}
    fc_tool_by_key: dict[tuple[int, int], tuple[str, str]] = {}
    fr_tool_by_key: dict[tuple[int, int], tuple[str, str]] = {}
    for m_idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
            continue
        for p_idx, p in enumerate(msg["parts"]):
            if not isinstance(p, dict):
                continue
            fc = p.get("functionCall")
            if isinstance(fc, dict):
                fc_id = fc.get("id")
                fc_name = str(fc.get("name") or "")
                fc_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                inner_tool = str(fc_args.get("ToolName") or fc_args.get("tool_name") or "").strip().lower()
                fc_tool_by_key[(m_idx, p_idx)] = (fc_name.rsplit("__", 1)[-1].rsplit(":", 1)[-1].lower(), inner_tool)
                if isinstance(fc_id, str) and fc_id:
                    pending_by_id[fc_id] = (m_idx, p_idx)
                elif fc_name:
                    pending_by_name.setdefault(fc_name, []).append((m_idx, p_idx))
                continue
            fr = p.get("functionResponse")
            if isinstance(fr, dict):
                fr_id = fr.get("id")
                fr_name = str(fr.get("name") or "")
                matched_key: tuple[int, int] | None = None
                if isinstance(fr_id, str) and fr_id in pending_by_id:
                    matched_key = pending_by_id.pop(fr_id)
                elif fr_name and fr_name in pending_by_name and pending_by_name[fr_name]:
                    matched_key = pending_by_name[fr_name].pop(0)
                if matched_key is not None:
                    fc_has_ok_response[matched_key] = not _fr_has_error(fr.get("response"))
                    if matched_key in fc_tool_by_key:
                        fr_tool_by_key[(m_idx, p_idx)] = fc_tool_by_key[matched_key]

    for m_idx, msg in enumerate(messages):
        global_idx = msg_offset + m_idx
        if total_messages > 0 and (total_messages - global_idx) <= eff_keep:
            out_messages.append(msg)
            continue
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
            out_messages.append(msg)
            continue

        msg_changed = False
        new_parts: list[Any] = []
        for p_idx, p in enumerate(msg["parts"]):
            if not isinstance(p, dict):
                new_parts.append(p)
                continue

            # 1. Unsigned functionCall args with successful functionResponse (never mutate signed functionCalls)
            fc = p.get("functionCall")
            if (
                isinstance(fc, dict)
                and fc_has_ok_response.get((m_idx, p_idx)) is True
                and "thoughtSignature" not in p
                and "thought_signature" not in p
                and "thoughtSignature" not in fc
                and "thought_signature" not in fc
                and isinstance(fc.get("args"), dict)
            ):
                fc_name = str(fc.get("name") or "tool")
                new_args, a_cnt, a_saved, args_changed = _archive_arg_dict(
                    fc["args"],
                    fc_name=fc_name,
                    context_store=context_store,
                    eff_min=eff_min,
                )
                if args_changed:
                    archived_count += a_cnt
                    saved_chars += a_saved
                    new_parts.append({**p, "functionCall": {**fc, "args": new_args}})
                    msg_changed = True
                    continue

            # 2. Frozen functionResponse payloads >= eff_min (never has thoughtSignature)
            fr = p.get("functionResponse")
            if isinstance(fr, dict):
                resp = fr.get("response")
                if isinstance(resp, dict) and (
                    resp.get("frostbyte_mitm_dedup")
                    or resp.get("frostbyte_arg_vault")
                    or resp.get("frostbyte_externalized")
                ):
                    new_parts.append(p)
                    continue
                raw_str = resp if isinstance(resp, str) else _dumps(resp)
                fr_name = str(fr.get("name") or "tool")
                short_fr = fr_name.rsplit("__", 1)[-1].rsplit(":", 1)[-1].lower()
                _, inner_fr = fr_tool_by_key.get((m_idx, p_idx), (short_fr, ""))
                if short_fr in _SKIP_FROZEN_RESP_TOOLS or inner_fr in _SKIP_FROZEN_RESP_TOOLS:
                    new_parts.append(p)
                    continue
                eff_resp_min = (
                    max(eff_min, 4096)
                    if (short_fr in _READ_SLICE_TOOLS or inner_fr in _READ_SLICE_TOOLS)
                    else eff_min
                )
                if len(raw_str) >= eff_resp_min and "[frostbyte: archived in ContextStore" not in raw_str[:220]:
                    stub = _archive_text_value(
                        context_store,
                        label=f"resp:{fr_name}",
                        text=raw_str,
                        kind=fr_name,
                    )
                    new_fr = dict(fr)
                    new_fr["response"] = {
                        "frostbyte_arg_vault": True,
                        "original_chars": len(raw_str),
                        "output": stub,
                    }
                    new_part = {**p, "functionResponse": new_fr}
                    new_len = len(_dumps(new_part))
                    old_len = len(_dumps(p))
                    if _meets_vault_savings(old_len, new_len, eff_min):
                        new_parts.append(new_part)
                        archived_count += 1
                        saved_chars += old_len - new_len
                        msg_changed = True
                        continue

            new_parts.append(p)

        out_messages.append({**msg, "parts": new_parts} if msg_changed else msg)

    return out_messages, archived_count, saved_chars


