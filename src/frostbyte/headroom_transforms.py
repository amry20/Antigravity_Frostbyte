"""Pure-Python deterministic context transforms inspired by Headroom.

Zero ML/ONNX dependencies, prefix-cache safe, and safe-mode aware:
1. JSON array csv-schema densification + statistical anomaly preservation
2. Prompt-conditioned relevance split for KEEP/DROP record selection
3. Cold-prefix recompaction + hold-back Read maturation (only when cache is cold)
4. Lossless reversible multi-line repeated block folding
5. Dense machine-generated line elision (minified JS/CSS, base64, RSC blobs)
6. Dropped-symbol manifest + passive prefix cache-volatility detector
"""

from __future__ import annotations

from collections import Counter
import csv
from dataclasses import dataclass
import io
import json
import math
import re
from typing import Any

from .safe_mode import detect_safe_mode
from .sqz_filters import MIN_NET_WIN_BYTES, meets_net_win_gate

DEFAULT_COLD_PREFIX_TTL_SEC = 330.0

_PROTECTED_TAG_RE = re.compile(
    r"(?:<USER_REQUEST>|<CONTEXT_SUMMARY>|<SYSTEM_MESSAGE>|<ADDITIONAL_METADATA>|\[FROSTBYTE_)",
    re.IGNORECASE,
)
_DATA_URI_B64_RE = re.compile(
    r"(data:[A-Za-z0-9.+/-]+;base64,)([A-Za-z0-9+/=_-]{240,})"
)
_B64_ONLY_RE = re.compile(r"^[A-Za-z0-9+/=_-]{400,}$")
_HIGH_SIGNAL_RE = re.compile(
    r"(?i)(?:\b(?:error|fatal|panic|exception|traceback|failed|failure|assert(?:ion)?error|syntaxerror|typeerror|keyerror|attributeerror|timeout|timed out|refused|denied)\b|exit\s+[1-9]\d*|verify\s+exit=[1-9]\d*)"
)
_ANOMALY_STATUS_OK = frozenset(
    {"ok", "success", "succeeded", "passed", "pass", "active", "healthy", "done", "completed", "true", "200", "201", "204", "ready", "running", "open"}
)
_ANOMALY_VALUE_RE = re.compile(
    r"(?i)(?:\b(?:err(?:or)?|fail(?:ed|ure)?|fatal|panic|crit(?:ical)?|warn(?:ing)?|timeout|exception|crash(?:ed)?|broken|denied|unhealthy|degraded|null|nan)\b|\b[45]\d{2}\b)"
)
_QUERY_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "have", "has", "are", "was", "were",
        "not", "but", "can", "will", "into", "out", "all", "any", "use", "using", "file", "files",
        "line", "lines", "code", "output", "result", "results", "data", "show", "check", "please",
        "yang", "dan", "ini", "itu", "untuk", "dari", "pada", "dengan", "tidak", "bisa", "ada",
        "akan", "juga", "sudah", "belum", "atau", "kalau", "jika", "coba", "tolong", "saya",
        "kamu", "kita", "lagi", "aja", "saja", "nya", "apa", "kenapa", "bagaimana", "oke",
    }
)
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{2,}")
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|\d+")
_REPEATED_BLOCK_MARKER_RE = re.compile(
    r"^\[repeated block #(\d+) \((\d+) lines, same as lines (\d+)-(\d+)\)\]$"
)
_SYMBOL_DEF_RE = re.compile(
    r"^\s*(?:"
    r"(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("
    r"|class\s+([A-Za-z_][A-Za-z0-9_]*)\b"
    r"|(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\("
    r"|(?:export\s+)?(?:interface|type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)\b"
    r"|(?:export\s+)?(?:const|let)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>"
    r"|(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*[<(]"
    r"|(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|impl)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
    r"|func\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\("
    r"|(?:static\s+|inline\s+|virtual\s+|extern\s+)*(?:[A-Za-z_][A-Za-z0-9_:<>*&]+\s+)+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*(?:const\s*)?\{"
    r")"
)
_VOLATILE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("iso_timestamp", re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\b")),
    ("wall_clock", re.compile(r"\bcurrent\s+(?:local\s+)?time\s*[:=]\s*[^\n<]{6,40}", re.IGNORECASE)),
    ("uuid_v4", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b", re.IGNORECASE)),
    ("ephemeral_id", re.compile(r"\b(?:request_id|trace_id|correlation_id|nonce)\s*[:=]\s*['\"]?[A-Za-z0-9_-]{10,}['\"]?", re.IGNORECASE)),
)
_READ_TOOL_NAMES = frozenset(
    {"read_file", "view_file", "fb_read_slices", "read_file_content", "get_file_contents", "cat_file"}
)
_WRITE_TOOL_NAMES = frozenset(
    {"edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content", "fb_apply_edits", "apply_patch", "patch_file"}
)


# ---------------------------------------------------------------------------
# 1. JSON Array csv-schema Densifier + Statistical Anomaly Preservation
# ---------------------------------------------------------------------------

def _infer_col_type(values: list[Any]) -> str:
    non_null = [v for v in values if v is not None]
    if not non_null:
        return "any"
    types: set[str] = set()
    for v in non_null:
        if isinstance(v, bool):
            types.add("bool")
        elif isinstance(v, int):
            types.add("int")
        elif isinstance(v, float):
            types.add("float")
        elif isinstance(v, str):
            types.add("str")
        else:
            types.add("json")
    if len(types) == 1:
        return next(iter(types))
    return "json"


def _encode_cell(val: Any, col_type: str) -> str:
    if val is None:
        return "__NULL__"
    if col_type == "bool":
        return "true" if val else "false"
    if col_type in {"int", "float"}:
        return str(val)
    if col_type == "str":
        return "\\" + val if val.startswith("\\") or val in {"__NULL__", "__MISSING__"} else val
    return json.dumps(val, ensure_ascii=False, separators=(",", ":"))


def _decode_cell(raw: str, col_type: str) -> Any:
    if raw == "__NULL__":
        return None
    if col_type == "bool":
        if raw == "true":
            return True
        if raw == "false":
            return False
    elif col_type == "int":
        return int(raw)
    elif col_type == "float":
        return float(raw)
    elif col_type == "str":
        return raw[1:] if raw.startswith("\\") else raw
    try:
        return json.loads(raw)
    except Exception:
        return raw


def _is_homogeneous_dict_array(arr: Any) -> tuple[bool, list[str]]:
    if not isinstance(arr, list) or len(arr) < 4:
        return False, []
    if not all(isinstance(item, dict) for item in arr):
        return False, []
    cols: list[str] = []
    seen: set[str] = set()
    total_keys = 0
    for item in arr:
        total_keys += len(item)
        for k in item.keys():
            ks = str(k)
            if not ks or ks != ks.strip() or any(c in ks for c in ",\r\n}:"):
                return False, []
            if ks not in seen:
                seen.add(ks)
                cols.append(ks)
    if len(cols) < 2 or len(cols) > 32:
        return False, []
    coverage = total_keys / max(1, len(arr) * len(cols))
    if coverage < 0.65:
        return False, []
    # Skip arrays whose values are predominantly huge nested structures
    nested_heavy = 0
    for item in arr[:20]:
        for v in item.values():
            if isinstance(v, (dict, list)) and len(json.dumps(v, ensure_ascii=False)) > 120:
                nested_heavy += 1
                break
    if nested_heavy > len(arr[:20]) // 3:
        return False, []
    return True, cols


def _detect_anomaly_indices(
    arr: list[dict[str, Any]],
    cols: list[str],
    query_tokens: set[str] | None = None,
) -> tuple[set[int], set[int], str]:
    """Identify error/outlier rows, query-matched rows, and a compact distribution summary."""
    n = len(arr)
    anomaly_idx: set[int] = set()
    query_idx: set[int] = set()
    low_q = {t.lower() for t in (query_tokens or set()) if len(t) >= 3}

    # 1. Explicit error/non-ok signals + value-only text for selective query matching
    row_value_texts: list[str] = []
    for idx, item in enumerate(arr):
        val_parts: list[str] = []
        for k, v in item.items():
            kl = str(k).lower()
            vs = str(v) if v is not None else ""
            vsl = vs.lower()
            if vsl:
                val_parts.append(vsl)
            if kl in {"error", "errors", "exception", "failure", "stderr"} and v not in (None, "", False, 0, []):
                anomaly_idx.add(idx)
            elif kl in {"status", "state", "level", "severity", "result", "outcome"} and vsl and vsl not in _ANOMALY_STATUS_OK:
                anomaly_idx.add(idx)
            elif kl in {"ok", "success", "passed"} and v is False:
                anomaly_idx.add(idx)
            elif isinstance(v, str) and len(v) <= 120 and _ANOMALY_VALUE_RE.search(v):
                anomaly_idx.add(idx)
        row_value_texts.append(" ".join(val_parts))

    if low_q and n > 0:
        # Only use selective query tokens that match row values in <= 40% of rows
        max_df = max(2, int(n * 0.40))
        selective_toks = [
            tok for tok in low_q
            if 0 < sum(1 for rv in row_value_texts if tok in rv) <= max_df
        ]
        if selective_toks:
            for idx, rv in enumerate(row_value_texts):
                if any(tok in rv for tok in selective_toks):
                    query_idx.add(idx)

    # 2. Categorical rarity & numeric outlier detection (when n >= 10)
    summary_bits: list[str] = []
    if n >= 10:
        for col in cols:
            vals = [item.get(col) for item in arr]
            str_vals = [str(v) for v in vals if isinstance(v, (str, bool)) and len(str(v)) <= 32]
            if len(str_vals) >= n * 0.7:
                counts = Counter(str_vals)
                if 2 <= len(counts) <= 10:
                    rare_thresh = max(1, int(n * 0.08))
                    for idx, item in enumerate(arr):
                        v = item.get(col)
                        if isinstance(v, (str, bool)) and counts.get(str(v), 0) <= rare_thresh:
                            anomaly_idx.add(idx)
                    if len(summary_bits) < 2 and col.lower() in {"status", "state", "level", "severity", "type", "kind", "env", "role"}:
                        top_c = ", ".join(f"{k}={c}" for k, c in counts.most_common(4))
                        summary_bits.append(f"{col}:{{{top_c}}}")
            num_vals = [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
            if len(num_vals) >= n * 0.7 and len(num_vals) >= 10:
                mean = sum(num_vals) / len(num_vals)
                var = sum((x - mean) ** 2 for x in num_vals) / len(num_vals)
                std = math.sqrt(var)
                if std > 0:
                    for idx, item in enumerate(arr):
                        v = item.get(col)
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            if abs(float(v) - mean) > 2.5 * std:
                                anomaly_idx.add(idx)

    return anomaly_idx, query_idx, "; ".join(summary_bits)


def _render_csv_schema_block(
    arr: list[dict[str, Any]],
    cols: list[str],
    kept_indices: list[int] | None = None,
    summary_note: str = "",
) -> str:
    col_types = {col: _infer_col_type([item.get(col) for item in arr]) for col in cols}
    spec = ",".join(f"{col}:{col_types[col]}" for col in cols)
    n = len(arr)
    if kept_indices is None or len(kept_indices) == n:
        header = f"[{n}]{{{spec}}}"
        rows_iter = list(range(n))
        omitted = 0
    else:
        header = f"[{n} kept={len(kept_indices)}]{{{spec}}}"
        rows_iter = kept_indices
        omitted = n - len(kept_indices)

    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n")
    for idx in rows_iter:
        item = arr[idx]
        writer.writerow([_encode_cell(item[col], col_types[col]) if col in item else "__MISSING__" for col in cols])
    body = buf.getvalue().removesuffix("\r\n")
    out = f"{header}\n{body}"
    if omitted > 0:
        sfx = f" ({summary_note})" if summary_note else ""
        out += f"\n# ... {omitted} items omitted{sfx}"
    return out


def expand_csv_schema(text: str) -> list[dict[str, Any]] | None:
    """Exact inverse decoder for lossless ``[N]{col:type,...}`` csv-schema blocks."""
    header, sep, csv_body = text.partition("\n")
    if not sep:
        return None
    m = re.fullmatch(r"\[(\d+)\]\{([^}]+)\}", header.strip())
    if not m:
        return None
    expected_n = int(m.group(1))
    col_specs: list[tuple[str, str]] = []
    for part in m.group(2).split(","):
        if ":" not in part:
            return None
        cname, ctype = part.rsplit(":", 1)
        col_specs.append((cname.strip(), ctype.strip()))
    reader = csv.reader(io.StringIO(csv_body, newline=""))
    rows: list[dict[str, Any]] = []
    for row in reader:
        if not row:
            continue
        if len(row) != len(col_specs):
            return None
        obj: dict[str, Any] = {}
        for (cname, ctype), raw_cell in zip(col_specs, row):
            if raw_cell != "__MISSING__":
                obj[cname] = _decode_cell(raw_cell, ctype)
        rows.append(obj)
    if len(rows) != expected_n:
        return None
    return rows


def densify_json_arrays(
    text: str,
    *,
    max_lossless_rows: int = 40,
    max_kept_rows: int = 28,
    allow_lossy: bool = False,
    skip_if_over_max_lossless: bool = False,
    query_tokens: set[str] | None = None,
    min_save_bytes: int = MIN_NET_WIN_BYTES,
) -> tuple[str, bool, str]:
    """Densify homogeneous JSON arrays to csv-schema (lossless <=40 rows, anomaly-preserving above).

    Returns ``(output_text, changed, mode)``.
    """
    stripped = text.strip()
    if len(stripped) < 200 or stripped[0] not in "[{":
        return text, False, ""
    try:
        parsed = json.loads(stripped)
    except Exception:
        return text, False, ""

    raw_bytes = len(text.encode("utf-8"))
    target_arr: list[dict[str, Any]] | None = None
    wrapper_meta: dict[str, Any] | None = None
    wrapper_key = ""

    if isinstance(parsed, list):
        ok, cols = _is_homogeneous_dict_array(parsed)
        if ok:
            target_arr = parsed
    elif isinstance(parsed, dict):
        best_k = ""
        best_cols: list[str] = []
        best_len = 0
        for k, v in parsed.items():
            if isinstance(v, list) and len(v) > best_len:
                ok, c = _is_homogeneous_dict_array(v)
                if ok:
                    best_k = str(k)
                    best_cols = c
                    best_len = len(v)
        if best_k:
            target_arr = parsed[best_k]
            cols = best_cols
            wrapper_key = best_k
            wrapper_meta = {k: v for k, v in parsed.items() if k != best_k}
    else:
        return text, False, ""

    if target_arr is None:
        return text, False, ""

    n = len(target_arr)
    kept_indices: list[int] | None = None
    summary_note = ""
    mode = "csv_schema_lossless"

    if n > max_lossless_rows:
        if skip_if_over_max_lossless:
            return text, False, ""
        if not allow_lossy or detect_safe_mode(text).matched:
            # Stay strictly lossless even above 40 rows if lossy is disabled or safe-mode active
            kept_indices = None
        else:
            anomaly_idx, query_idx, summary_note = _detect_anomaly_indices(
                target_arr, cols, query_tokens=query_tokens
            )
            head_k = min(5, n)
            tail_k = min(3, max(0, n - head_k))
            must_keep: list[int] = list(range(head_k))
            tail_indices = list(range(n - tail_k, n))
            priority = sorted(anomaly_idx | query_idx, key=lambda i: (i not in query_idx, i not in anomaly_idx, i))
            priority_extra = [i for i in priority if i not in must_keep and i not in tail_indices]
            budget_extra = max(0, max_kept_rows - len(must_keep) - len(tail_indices))
            kept_set = set(must_keep) | set(tail_indices) | set(priority_extra[:budget_extra])
            missed = (len(anomaly_idx - kept_set), len(query_idx - kept_set))
            if any(missed):
                summary_note = "; ".join(filter(None, [summary_note, f"{missed[0]} anomaly and {missed[1]} query hits omitted; consult raw source"]))
            kept_indices = sorted(kept_set)
            mode = "csv_schema_anomaly"

    block = _render_csv_schema_block(target_arr, cols, kept_indices=kept_indices, summary_note=summary_note)
    if wrapper_meta is not None:
        meta_line = json.dumps(wrapper_meta, ensure_ascii=False, separators=(",", ":"))
        out = f"{meta_line}\n{wrapper_key}:\n{block}"
    else:
        out = block

    out_bytes = len(out.encode("utf-8"))
    if not meets_net_win_gate(raw_bytes, out_bytes, min_save_bytes=min_save_bytes):
        return text, False, ""
    return out, True, mode


# ---------------------------------------------------------------------------
# 2. Prompt-Conditioned Relevance Split
# ---------------------------------------------------------------------------

def build_relevance_query(
    user_prompt: str = "",
    tool_name: str = "",
    tool_args: dict[str, Any] | None = None,
) -> set[str]:
    """Extract clean information-need tokens from user prompt + triggering tool args."""
    chunks: list[str] = []
    if user_prompt:
        chunks.append(user_prompt[:1200])
    if isinstance(tool_args, dict):
        for k in ("path", "Path", "AbsolutePath", "TargetFile", "pattern", "query", "symbol", "command", "CommandLine", "intent"):
            v = tool_args.get(k)
            if isinstance(v, str) and v.strip():
                chunks.append(v[:300])
        for k in ("queries",):
            v = tool_args.get(k)
            if isinstance(v, list):
                for item in v[:6]:
                    if isinstance(item, str):
                        chunks.append(item[:120])
                    elif isinstance(item, dict) and isinstance(item.get("pattern"), str):
                        chunks.append(item["pattern"][:120])
    joined = " ".join(chunks)
    tokens: set[str] = set()
    for m in _TOKEN_RE.finditer(joined):
        raw_tok = m.group(0).strip("._-")
        low = raw_tok.lower()
        if len(low) >= 3 and low not in _QUERY_STOPWORDS:
            tokens.add(low)
        # Split snake_case & camelCase identifiers into sub-tokens too
        for piece in re.split(r"[_./-]+", raw_tok):
            for sub in _CAMEL_SPLIT_RE.findall(piece):
                sl = sub.lower()
                if len(sl) >= 3 and sl not in _QUERY_STOPWORDS:
                    tokens.add(sl)
    if tool_name and tool_name.lower() in tokens:
        tokens.discard(tool_name.lower())
    return tokens


def _segment_records(text: str) -> list[list[str]]:
    lines = text.splitlines()
    if len(lines) <= 12:
        return [lines]
    # Try natural paragraph / section segmentation first
    segments: list[list[str]] = []
    cur: list[str] = []
    for ln in lines:
        is_break = (
            not ln.strip()
            or ln.startswith(("### ", "## ", "--- ", "=== ", "diff --git ", "@@ "))
        )
        if is_break and len(cur) >= 3:
            if not ln.strip():
                cur.append(ln)
                segments.append(cur)
                cur = []
                continue
            segments.append(cur)
            cur = [ln]
            continue
        cur.append(ln)
    if cur:
        segments.append(cur)
    if len(segments) >= 4 and max(len(s) for s in segments) <= 45:
        return segments
    # Fallback: fixed 8-line records
    chunk_sz = 8
    return [lines[i : i + chunk_sz] for i in range(0, len(lines), chunk_sz)]


def relevance_split_text(
    text: str,
    query_tokens: set[str],
    *,
    max_chars: int = 2400,
    min_save_bytes: int = MIN_NET_WIN_BYTES,
) -> tuple[str, bool]:
    """Keep the most query-relevant + high-signal segments within ``max_chars`` in original order."""
    if not query_tokens or len(text) <= max_chars or max_chars < 320:
        return text, False
    segments = _segment_records(text)
    if len(segments) < 4:
        return text, False

    seg_texts = ["\n".join(seg) for seg in segments]
    seg_lows = [st.lower() for st in seg_texts]
    num_segs = len(segments)

    # Document-frequency weighting (IDF across segments) so rare query terms dominate
    df: dict[str, int] = {}
    for tok in query_tokens:
        cnt = sum(1 for sl in seg_lows if tok in sl)
        if cnt > 0:
            df[tok] = cnt
    if not df:
        return text, False

    scores: list[tuple[float, int]] = []
    any_query_hit = False
    for idx, sl in enumerate(seg_lows):
        q_score = 0.0
        for tok, freq in df.items():
            if tok in sl:
                idf = math.log((num_segs + 1.0) / (freq + 0.5)) + 1.0
                # Boost longer specific identifiers over short words
                q_score += idf * (1.5 if len(tok) >= 6 else 1.0)
        if q_score > 0:
            any_query_hit = True
        sig_boost = 2.5 if _HIGH_SIGNAL_RE.search(seg_texts[idx]) else 0.0
        anchor_boost = 1.6 if idx == 0 else (1.1 if idx == num_segs - 1 else 0.0)
        scores.append((q_score + sig_boost + anchor_boost, idx))

    if not any_query_hit:
        return text, False

    scores.sort(key=lambda x: (x[0], -x[1]), reverse=True)
    kept_indices: set[int] = set()
    used_chars = 0
    reserve = 120
    for sc, idx in scores:
        if sc <= 0:
            continue
        seg_len = len(seg_texts[idx]) + 2
        if used_chars + seg_len <= max_chars - reserve:
            kept_indices.add(idx)
            used_chars += seg_len
        elif not kept_indices and seg_len > max_chars - reserve:
            kept_indices.add(idx)
            break

    if not kept_indices or len(kept_indices) == num_segs:
        return text, False

    ordered = sorted(kept_indices)
    out_parts: list[str] = []
    prev_idx = -1
    for idx in ordered:
        if prev_idx >= 0 and idx > prev_idx + 1:
            omitted_lines = sum(len(segments[j]) for j in range(prev_idx + 1, idx))
            out_parts.append(f"... [{omitted_lines} lines omitted] ...")
        elif prev_idx == -1 and idx > 0:
            omitted_lines = sum(len(segments[j]) for j in range(0, idx))
            out_parts.append(f"... [{omitted_lines} leading lines omitted] ...")
        out_parts.append(seg_texts[idx])
        prev_idx = idx
    if prev_idx < num_segs - 1:
        omitted_lines = sum(len(segments[j]) for j in range(prev_idx + 1, num_segs))
        out_parts.append(f"... [{omitted_lines} trailing lines omitted] ...")

    out = "\n".join(out_parts)
    raw_b = len(text.encode("utf-8"))
    out_b = len(out.encode("utf-8"))
    if not meets_net_win_gate(raw_b, out_b, min_save_bytes=min_save_bytes):
        return text, False
    return out, True


# ---------------------------------------------------------------------------
# 4. Lossless Reversible Multi-Line Repeated Block Folding
# ---------------------------------------------------------------------------

def fold_repeated_blocks(
    text: str,
    *,
    min_block_lines: int = 3,
    max_block_lines: int = 16,
    min_block_chars: int = 80,
    min_save_bytes: int = MIN_NET_WIN_BYTES,
) -> tuple[str, bool]:
    """Losslessly fold repeated verbatim multi-line blocks into exact back-references."""
    if not text or len(text) < 240:
        return text, False
    if _PROTECTED_TAG_RE.search(text):
        return text, False
    if "[repeated block #" in text or "```" in text or "~~~" in text:
        return text, False
    # Only fold LF logs with positive record signatures.
    lines = text.splitlines()
    n = len(lines)
    if n < min_block_lines * 2 or "\n".join(lines) + ("\n" if text.endswith("\n") else "") != text:
        return text, False
    log_start = re.compile(r"^\s*(?:\[?(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL)\b|\d{4}-\d\d-\d\d[T ])")
    log_frame = re.compile(r"^(?:\s+(?:at\s+|File\s+|retrying\b|\S)|(?:Traceback\s*\(|Caused by:|E\s{2,}|[A-Z][A-Za-z0-9_.]*(?:Error|Exception|Warning)\s*:))")
    log_event = re.compile(r"^event #\d+$")
    code_stmt = re.compile(
        r"^(?:def |async def |class |import |from |function |export |interface |struct |fn |const |let |var |[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]+\])?\s*=\s*)"
    )
    if sum(1 for ln in lines if log_start.match(ln)) < 2 and sum(1 for ln in lines if log_event.fullmatch(ln)) < 2:
        return text, False
    if any(code_stmt.match(ln) for ln in lines):
        return text, False
    if not all(
        not ln.strip() or log_start.match(ln) or log_frame.match(ln) or log_event.fullmatch(ln) for ln in lines
    ):
        return text, False

    # Build index of candidate blocks and greedily fold longest repeating runs
    out_lines: list[str] = []
    # Map block tuple -> (block_id, out_start_1based, out_end_1based)
    seen_blocks: dict[tuple[str, ...], tuple[int, int, int]] = {}
    next_block_id = 1
    folded_count = 0
    i = 0

    while i < n:
        matched_ref: tuple[int, int, int, int] | None = None  # (bid, length, ref_start, ref_end)
        max_try = min(max_block_lines, n - i)
        for blen in range(max_try, min_block_lines - 1, -1):
            key = tuple(lines[i : i + blen])
            ref = seen_blocks.get(key)
            if ref is not None:
                matched_ref = (ref[0], blen, ref[1], ref[2])
                break
        if matched_ref is not None:
            bid, blen, r_start, r_end = matched_ref
            out_lines.append(f"[repeated block #{bid} ({blen} lines, same as lines {r_start}-{r_end})]")
            folded_count += 1
            i += blen
            continue

        out_idx_1based = len(out_lines) + 1
        out_lines.append(lines[i])
        # Register blocks ending at this newly emitted output line
        cur_out_len = len(out_lines)
        for blen in range(min_block_lines, min(max_block_lines, cur_out_len) + 1):
            window = tuple(out_lines[cur_out_len - blen : cur_out_len])
            if window in seen_blocks:
                continue
            if any(_REPEATED_BLOCK_MARKER_RE.match(ln) for ln in window):
                continue
            non_blank = sum(1 for ln in window if ln.strip())
            if non_blank < 2:
                continue
            if sum(len(ln) for ln in window) < min_block_chars:
                continue
            start_1 = cur_out_len - blen + 1
            seen_blocks[window] = (next_block_id, start_1, cur_out_len)
            next_block_id += 1
        i += 1

    if folded_count == 0:
        return text, False

    out = "\n".join(out_lines)
    if text.endswith("\n"):
        out += "\n"
    if not meets_net_win_gate(len(text.encode("utf-8")), len(out.encode("utf-8")), min_save_bytes=min_save_bytes):
        return text, False
    return out, True


def unfold_repeated_blocks(text: str) -> str:
    """Exact inverse of :func:`fold_repeated_blocks`."""
    if "[repeated block #" not in text:
        return text
    src_lines = text.splitlines()
    # Lines in folded text reference 1-based line numbers in the folded output stream
    reconstructed: list[str] = []
    for ln in src_lines:
        m = _REPEATED_BLOCK_MARKER_RE.match(ln)
        if m:
            r_start = int(m.group(3))
            r_end = int(m.group(4))
            if 1 <= r_start <= r_end <= len(src_lines):
                reconstructed.extend(src_lines[r_start - 1 : r_end])
                continue
        reconstructed.append(ln)
    out = "\n".join(reconstructed)
    if text.endswith("\n"):
        out += "\n"
    return out


# ---------------------------------------------------------------------------
# 5. Dense Machine-Generated Line Elider
# ---------------------------------------------------------------------------

def is_dense_line(line: str) -> bool:
    """Return True if line is a dense machine-generated blob (minified JS/CSS, base64, RSC)."""
    n = len(line)
    if n < 400:
        return False
    if _PROTECTED_TAG_RE.search(line):
        return False
    s = line.strip()
    if _HIGH_SIGNAL_RE.search(s) or re.match(r"(?:at\s|File\s|#\d+\s|Caused by:)", s):
        return False
    if _DATA_URI_B64_RE.search(s) or _B64_ONLY_RE.fullmatch(s):
        return True
    if n < 800:
        return False
    # Do not elide structured JSON objects/arrays (leave those for JSON compactors)
    if s and s[0] in "[{" and '":' in s[:300]:
        return False
    ws_ratio = sum(ch.isspace() for ch in s) / max(1, len(s))
    if re.match(r'^[0-9a-f]+:(?:[A-Z])?[\[{"]', s) and ws_ratio < 0.085:
        return True
    if (s.count(";") >= 8 or s.count("}{") >= 8) and any(ch in s for ch in "{}"):
        return ws_ratio < 0.13
    return False


def elide_dense_lines(
    text: str,
    *,
    min_save_bytes: int = MIN_NET_WIN_BYTES,
) -> tuple[str, int]:
    """Elide dense machine-generated single lines (minified JS/CSS, base64, RSC)."""
    if not text or len(text) < 400:
        return text, 0
    lines = text.splitlines()
    out_lines: list[str] = []
    elided = 0
    for ln in lines:
        if _PROTECTED_TAG_RE.search(ln):
            out_lines.append(ln)
            continue
        if _DATA_URI_B64_RE.search(ln):
            def _repl_b64(m: re.Match[str]) -> str:
                return f"{m.group(1)}[base64 elided: {len(m.group(2))} chars]"
            new_ln = _DATA_URI_B64_RE.sub(_repl_b64, ln)
            if new_ln != ln:
                out_lines.append(new_ln)
                elided += 1
                continue
        if is_dense_line(ln):
            prefix = ln[:64].rstrip()
            out_lines.append(f"{prefix}... [dense line elided: {len(ln):,} chars]")
            elided += 1
            continue
        out_lines.append(ln)

    if elided == 0:
        return text, 0
    out = "\n".join(out_lines)
    if text.endswith("\n"):
        out += "\n"
    if not meets_net_win_gate(len(text.encode("utf-8")), len(out.encode("utf-8")), min_save_bytes=min_save_bytes):
        return text, 0
    return out, elided


# ---------------------------------------------------------------------------
# 6a. Dropped-Symbol Manifest
# ---------------------------------------------------------------------------

def extract_omitted_symbols(text_or_lines: str | list[str], *, max_symbols: int = 12) -> list[str]:
    """Extract function/class/interface/struct symbol names from omitted code lines."""
    lines = text_or_lines.splitlines() if isinstance(text_or_lines, str) else list(text_or_lines)
    symbols: list[str] = []
    seen: set[str] = set()
    for ln in lines:
        m = _SYMBOL_DEF_RE.match(ln)
        if not m:
            continue
        for grp in m.groups():
            if grp and grp not in seen and grp not in {"if", "for", "while", "switch", "catch", "return"}:
                seen.add(grp)
                symbols.append(grp)
                break
        if len(symbols) >= max_symbols * 2:
            break
    return symbols


def format_omitted_symbols_note(symbols: list[str], *, max_show: int = 8) -> str:
    """Format a compact 1-line manifest of omitted symbols."""
    if not symbols:
        return ""
    shown = symbols[:max_show]
    extra = len(symbols) - len(shown)
    sfx = f" (+{extra} more)" if extra > 0 else ""
    return f"[omitted symbols: {', '.join(shown)}{sfx}]"


# ---------------------------------------------------------------------------
# 6b. Passive Cache Volatility Detector (Detector-Only, Never Mutates)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class VolatileFinding:
    kind: str
    sample: str
    location: str
    msg_index: int = -1


def _scan_volatile_text(text: str, *, location: str, msg_index: int, limit: int = 12) -> list[VolatileFinding]:
    findings: list[VolatileFinding] = []
    seen: set[tuple[str, str]] = set()
    for kind, rx in _VOLATILE_PATTERNS:
        for m in rx.finditer(text):
            sample = m.group(0)[:60]
            key = (kind, sample)
            if key in seen:
                continue
            seen.add(key)
            findings.append(VolatileFinding(kind=kind, sample=sample, location=location, msg_index=msg_index))
            if len(findings) >= limit:
                return findings
    return findings


def detect_volatile_prefix(
    contents: list[Any],
    *,
    system_instruction: Any = None,
    freeze_until: int | None = None,
) -> list[VolatileFinding]:
    """Passively detect cache-busting volatile tokens in system_instruction or frozen prefix."""
    findings: list[VolatileFinding] = []
    if system_instruction is not None:
        sys_txt = system_instruction if isinstance(system_instruction, str) else json.dumps(system_instruction, ensure_ascii=False)
        findings.extend(_scan_volatile_text(sys_txt, location="system_instruction", msg_index=-1))

    if isinstance(contents, list) and contents:
        # Only inspect strictly frozen prefix (never the latest live turn)
        cutoff = max(0, min(len(contents) - 1, freeze_until if freeze_until is not None else len(contents) - 1))
        for idx in range(cutoff):
            msg = contents[idx]
            if not isinstance(msg, dict):
                continue
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue
            for p in parts:
                if not isinstance(p, dict):
                    continue
                txt = p.get("text")
                if isinstance(txt, str) and txt:
                    # Skip Antigravity metadata tags in frozen turns unless wall-clock leaked into system_instruction
                    cleaned = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", txt, flags=re.DOTALL | re.IGNORECASE)
                    if cleaned.strip():
                        findings.extend(_scan_volatile_text(cleaned, location="frozen_prefix", msg_index=idx))
                if len(findings) >= 16:
                    return findings[:16]
    return findings[:16]


# ---------------------------------------------------------------------------
# 3. Cold-Prefix Recompaction + Hold-Back Read Maturation
# ---------------------------------------------------------------------------

def is_cold_prefix(
    *,
    idle_seconds: float | None,
    ttl_sec: float = DEFAULT_COLD_PREFIX_TTL_SEC,
    prior_cached_tokens: int | None = None,
    prior_input_tokens: int = 0,
) -> bool:
    """Return True only when the provider prompt cache is confidently cold/expired."""
    return (
        (prior_cached_tokens is None or prior_cached_tokens == 0)
        and idle_seconds is not None
        and ttl_sec > 0
        and idle_seconds >= max(DEFAULT_COLD_PREFIX_TTL_SEC, ttl_sec)
    )


def _extract_fc_paths(name: str, args: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for k in ("path", "Path", "AbsolutePath", "TargetFile", "file"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            paths.append(v.strip().replace("\\", "/").lower())
    for list_key in ("requests", "edits"):
        items = args.get(list_key)
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    p = it.get("path") or it.get("Path")
                    if isinstance(p, str) and p.strip():
                        paths.append(p.strip().replace("\\", "/").lower())
    return paths


def _unwrap_fc_name_args(fc: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    name = str(fc.get("name") or "")
    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
    if name == "call_mcp_tool" and isinstance(args.get("ToolName"), str):
        inner = args.get("Arguments")
        return str(args["ToolName"]), (inner if isinstance(inner, dict) else {})
    return name, args


def _mature_read_text(path_label: str, text: str) -> str | None:
    lines = text.splitlines()
    if len(text) < 1200 or len(lines) < 20:
        return None
    symbols = extract_omitted_symbols(lines, max_symbols=16)
    head_preview = "\n".join(lines[:6]).rstrip()
    sym_note = format_omitted_symbols_note(symbols, max_show=12)
    parts = [
        f"[matured-read: {path_label or 'file'} ({len(text):,} chars, {len(lines)} lines — re-read via fb_read_slices if editing)]",
    ]
    if sym_note:
        parts.append(sym_note)
    if head_preview:
        parts.append(head_preview)
    out = "\n".join(parts)
    if len(out) >= int(len(text) * 0.65) or (len(text) - len(out)) < 400:
        return None
    return out


def cold_recompact_prefix(
    contents: list[Any],
    *,
    active_tail_messages: int = 6,
    min_read_chars: int = 1600,
) -> tuple[list[Any], dict[str, int]]:
    """Recompact matured old reads & lossless prefix noise ONLY on confirmed cold-prefix turns.

    Fresh reads inside the last ``active_tail_messages`` messages stay 100% verbatim.
    """
    stats = {"matured_reads": 0, "folded_outputs": 0, "chars_saved": 0}
    if not isinstance(contents, list) or len(contents) <= active_tail_messages + 1:
        return contents, stats

    cutoff = len(contents) - max(2, int(active_tail_messages))

    # Pass 1: map call_id -> (eff_name, paths) and record last write/ref index per path
    fc_by_id: dict[str, tuple[str, list[str]]] = {}
    last_write_idx: dict[str, int] = {}
    last_ref_idx: dict[str, int] = {}

    for idx, msg in enumerate(contents):
        if not isinstance(msg, dict):
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        for p in parts:
            if not isinstance(p, dict):
                continue
            fc = p.get("functionCall")
            if isinstance(fc, dict):
                eff_name, eff_args = _unwrap_fc_name_args(fc)
                paths = _extract_fc_paths(eff_name, eff_args)
                fc_id = fc.get("id")
                if isinstance(fc_id, str) and fc_id:
                    fc_by_id[fc_id] = (eff_name, paths)
                for fp in paths:
                    last_ref_idx[fp] = idx
                    if eff_name in _WRITE_TOOL_NAMES:
                        last_write_idx[fp] = idx

    # Pass 2: compact matured reads & lossless prefix blobs strictly before cutoff
    out_contents: list[Any] | None = None
    for idx in range(cutoff):
        msg = contents[idx]
        if not isinstance(msg, dict):
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        new_parts: list[Any] | None = None

        for p_idx, p in enumerate(parts):
            if not isinstance(p, dict):
                continue
            fr = p.get("functionResponse")
            if not isinstance(fr, dict):
                continue
            fr_id = fr.get("id")
            eff_name, paths = fc_by_id.get(str(fr_id or ""), (str(fr.get("name") or ""), []))
            resp = fr.get("response")
            field_key: str | None = None
            if isinstance(resp, str):
                txt = resp
            elif isinstance(resp, dict):
                txt = ""
                for k in ("output", "text"):
                    v = resp.get(k)
                    if isinstance(v, str) and len(v) >= 600:
                        txt = v
                        field_key = k
                        break
                if field_key is None:
                    continue
            else:
                continue

            head = txt[:160]
            if (
                "[matured-read:" in head
                or "[deduped:" in head
                or "[reread-diff:" in head
                or "[frostbyte:" in head
                or _PROTECTED_TAG_RE.search(txt)
                or detect_safe_mode(txt).matched
            ):
                continue

            replacement: str | None = None
            is_read = eff_name in _READ_TOOL_NAMES
            if is_read and len(txt) >= min_read_chars and paths:
                # Hold-back maturation: only mature if superseded by later edit OR quiet since before cutoff
                matured = all(
                    (last_write_idx.get(fp, -1) > idx) or (last_ref_idx.get(fp, -1) < cutoff)
                    for fp in paths
                )
                if matured:
                    replacement = _mature_read_text(", ".join(paths[:3]), txt)
                    if replacement is not None:
                        stats["matured_reads"] += 1

            if replacement is None and not is_read and len(txt) >= 1000:
                cur_txt = txt
                cur_txt, _ = elide_dense_lines(cur_txt)
                cur_txt, _ = fold_repeated_blocks(cur_txt)
                cur_txt, _, _ = densify_json_arrays(cur_txt, allow_lossy=False)
                if len(txt) - len(cur_txt) >= 240:
                    replacement = cur_txt
                    stats["folded_outputs"] += 1

            if replacement is not None:
                stats["chars_saved"] += len(txt) - len(replacement)
                if new_parts is None:
                    new_parts = list(parts)
                new_resp: Any = replacement if field_key is None else {**resp, field_key: replacement}
                new_parts[p_idx] = {"functionResponse": {**fr, "response": new_resp}}

        if new_parts is not None:
            if out_contents is None:
                out_contents = list(contents)
            out_contents[idx] = {**msg, "parts": new_parts}

    return (out_contents if out_contents is not None else contents), stats
