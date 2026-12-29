"""Deterministic structured epoch memory, extraction, and grounding gate.

Keeps decisions, exact metrics/numbers, commit hashes, file paths, ideas
(including IDEAS report sections and expansion proposals), open tasks,
risks, unverified claims, and active constraints outside raw narrative so
compaction/pruning cannot silently drop them.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

EPOCH_MEMORY_MARKER = "[FROSTBYTE_EPOCH_MEMORY"
EPOCH_MEMORY_END_MARKER = "[/FROSTBYTE_EPOCH_MEMORY]"
_EPOCH_MEMORY_HEADER_RE = re.compile(
    r"(?m)^\[FROSTBYTE_EPOCH_MEMORY\s+rev=\d+\s+digest=[^\s\]]+\]\s*$"
)


def has_injected_epoch_memory(text: str) -> bool:
    """Return True only when ``text`` contains an actual rendered Epoch Memory block header."""
    return find_injected_epoch_memory_pos(text) >= 0


def find_injected_epoch_memory_span(text: str) -> tuple[int, int] | None:
    """Return ``(start, end)`` of a complete injected Epoch Memory block outside summary/fences."""
    from frostbyte.native_summary import find_native_block_span

    return find_native_block_span(text, _EPOCH_MEMORY_HEADER_RE, EPOCH_MEMORY_END_MARKER)


def find_injected_epoch_memory_pos(text: str) -> int:
    """Find a complete injected block outside summary text and code fences."""
    span = find_injected_epoch_memory_span(text)
    return span[0] if span is not None else -1

DEFAULT_MAX_OPEN_IDEAS = 20
DEFAULT_MAX_RESOLVED_IDEAS = 10
DEFAULT_MAX_DECISIONS = 25
DEFAULT_MAX_NUMBERS = 40
DEFAULT_MAX_HASHES = 30
DEFAULT_MAX_FILES = 40
DEFAULT_MAX_OPEN_TASKS = 20
DEFAULT_MAX_CONSTRAINTS = 20
DEFAULT_MAX_RISKS = 15
DEFAULT_MAX_UNVERIFIED = 15

# Section heading detector (markdown #, bold **, or plain LABEL:)
_SECTION_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s+)?(?:\*{1,2})?"
    r"(ROOT\s+CAUSE|AKAR\s+MASALAH|DECISION|KEPUTUSAN|EVIDENCE|BUKTI|"
    r"RISKS?|RISIKO|VERIFY|VERIFIED|VERIFICATION|"
    r"IDEAS?|IDE|USULAN|PROPOSALS?|EXPANSION\s+PROPOSALS?|"
    r"UNVERIFIED|BELUM\s+TERVERIFIKASI|"
    r"OPEN\s+TASKS?|NEXT\s+STEPS?|PENDING|BELUM\s+SELESAI|TODO|"
    r"CONSTRAINTS?|LARANGAN|DILARANG(?:\s+KERAS)?|WAJIB|JANGAN|"
    r"RESULT|HASIL|SUMMARY|RINGKASAN)"
    r"(?:\*{1,2})?\s*[:\-—–]?\s*(.*)$",
    re.IGNORECASE,
)

# Inline stop headings that end a captured section even if not in our schema
_OTHER_HEADING_RE = re.compile(r"^\s*(?:#{1,6}\s+|\*\*[A-Z][^*]{2,40}\*\*\s*:?|[A-Z][A-Z /_-]{3,32}\s*:)\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•+]|\d+[.)])\s+")
_PROPOSED_TAG_RE = re.compile(r"\[PROPOSED[^\]]*\]", re.IGNORECASE)

# Extractors
_HASH_RE = re.compile(r"\b([0-9a-f]{7,40})\b", re.IGNORECASE)
# Longest extensions first + trailing boundary so usage.jsonl never matches usage.js or usage.json.
# Exclude '%' in lookbehind so URL-encoded paths like Super%20RTK/src/a.py never emit 20RTK/src/a.py.
_FILE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_@%])([A-Za-z0-9_./\\-]+\.(?:jsonl|json|jsx|js|tsx|ts|yaml|yml|html|css|toml|sql|bat|md|py|sh|go|rs)(?![A-Za-z0-9_])(?::\d+(?:-\d+)?)?)"
)
_MD_FILE_URI_RE = re.compile(r"\(file://[^)]+\)", re.IGNORECASE)
_NUMBER_TOKEN_RE = re.compile(
    r"\b(\d[\d,._]*(?:\s*(?:passed|failed|warnings?|errors?|tokens?|tok|detik|sec|ms|s|m|h|files?|lines?|bytes?|chars?|KB|MB|GB|K|M|x|%))?)\b",
    re.IGNORECASE,
)
_UNIT_NUMBER_RE = re.compile(
    r"\b\d[\d,._]*(?:\.\d+)?\s*(?:passed|failed|warnings?|errors?|tokens?|tok|detik|sec|ms|s|files?|lines?|bytes?|chars?|KB|MB|GB|K|M|x|%)\b",
    re.IGNORECASE,
)
_METRIC_NUMBER_RE = re.compile(
    r"(?:\b\d{1,3}(?:[.,_]\d{3})+\b|\b\d+\.\d+\b|\b\d{3,}\b)"
)
_CONSTRAINT_INLINE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:dilarang(?:\s+keras)?|wajib|jangan|must\s+not|never|forbidden)\b"
    r"|\b(?:tidak\s+usah|gak\s+usah|nggak\s+usah|biarkan\s+saja|tahan\s+dulu|jangan\s+dulu|nanti\s+saja)\b"
    r")"
)
_DECISION_INLINE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:decision|keputusan|root\s+cause|diputuskan|memutuskan)\b"
    r"|\bkita\s+pakai\s+.+?\s+saja\b"
    r"|\bmulai\s+sekarang\b"
    r")"
)
_IDEA_INLINE_RE = re.compile(
    r"(?i)(?:^|[.!?]\s+|[,;]\s+)\bnanti\s+(?!saja\b)(?:kita\s+|bisa\s+|coba\s+)?[a-z]"
)
_OPEN_TASK_INLINE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:besok\s+)?masih\s+(?:harus|perlu|belum)\b"
    r"|\bharus\s+(?:commit|restart|cek|uji|fix|tambah|hapus|update|perbaiki|push|deploy)\b"
    r"|\bbelum\s+selesai\b"
    r")"
)

_HOOK_NOISE_LINE_RE = re.compile(
    r"(?i)(?:"
    r"\[FrostByte\s+(?:Live\s+Git\s+State|Mini-Team|Tactical\s+Briefing)"
    r"|\[/?FROSTBYTE_(?:CONTINUITY_BUNDLE|PROMPT_IMPROVE|TACTICAL_BRIEFING)"
    r"|</?(?:SYSTEM_MESSAGE|ADDITIONAL_METADATA|frostbyte_verified_ground_truth|frostbyte_resume)\b"
    r"|The\s+following\s+(?:is\s+a\s+<SYSTEM_MESSAGE>|system\s+message\s+was\s+injected\s+by\s+a\s+PreInvocation\s+hook)"
    r"|STRICT\s+RULE:\s+(?:Prior-turn\s+git/working-tree|Do\s+NOT\s+assert\s+git/working-tree)"
    r")"
)
_TELEMETRY_ROW_RE = re.compile(r"^\s*\d{2}:\d{2}:\d{2}\s+(?:\S+\s+){1,6}.*\d[\d,._]*ms\b")
_BARE_MS_RE = re.compile(r"^\d[\d,._]*(?:\.\d+)?\s*ms$", re.IGNORECASE)


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip())


def _norm_key(text: str) -> str:
    cleaned = re.sub(r"[`*]+", "", _normalize_ws(text))
    return cleaned.lower().strip(" .,:;-•")


def _is_commit_hash(token: str) -> bool:
    low = token.lower()
    if len(low) < 7 or len(low) > 40:
        return False
    # Exclude pure decimal numbers (e.g., 1234567) and pure alpha words (e.g., 'deadbeef' allowed if has digit or known hex len)
    has_digit = any(ch.isdigit() for ch in low)
    has_hex_alpha = any(ch in "abcdef" for ch in low)
    if not has_digit:
        return False
    if not has_hex_alpha and len(low) <= 10:
        # Pure digits of length 7-10 are almost always counts/timestamps, not git SHAs
        return False
    return True


def _normalize_number(token: str) -> str:
    return re.sub(r"[,_\s]+", "", token.strip().lower())


def _normalize_path(token: str) -> str:
    return token.strip().replace("\\", "/").lstrip("./").lower()


def _idea_id(text: str) -> str:
    return hashlib.sha256(_norm_key(text).encode("utf-8")).hexdigest()[:10]


def _classify_section(label: str) -> str | None:
    low = _normalize_ws(label).lower()
    if low in {"idea", "ideas", "ide", "usulan", "proposal", "proposals", "expansion proposal", "expansion proposals"}:
        return "ideas"
    if low in {"decision", "keputusan"}:
        return "decisions"
    if low in {"root cause", "akar masalah"}:
        return "decisions"
    if low in {"risk", "risks", "risiko"}:
        return "risks"
    if low in {"unverified", "belum terverifikasi"}:
        return "unverified"
    if low in {"open task", "open tasks", "next step", "next steps", "pending", "belum selesai", "todo"}:
        return "open_tasks"
    if low.startswith(("constraint", "larangan", "dilarang", "wajib", "jangan")):
        return "constraints"
    if low in {"verify", "verified", "verification", "bukti", "evidence"}:
        return "verify"
    if low in {"result", "hasil", "summary", "ringkasan"}:
        return "other"
    return None


def empty_epoch_memory() -> dict[str, Any]:
    return {
        "decisions": [],
        "numbers": [],
        "hashes": [],
        "files": [],
        "ideas": [],
        "open_tasks": [],
        "constraints": [],
        "risks": [],
        "unverified": [],
    }


def compute_memory_digest(memory: dict[str, Any]) -> str:
    canonical = json.dumps(
        {
            "decisions": list(memory.get("decisions") or []),
            "numbers": list(memory.get("numbers") or []),
            "hashes": list(memory.get("hashes") or []),
            "files": list(memory.get("files") or []),
            "ideas": [
                {
                    "id": str(i.get("id") or ""),
                    "text": str(i.get("text") or ""),
                    "status": str(i.get("status") or "open"),
                }
                for i in (memory.get("ideas") or [])
                if isinstance(i, dict)
            ],
            "open_tasks": list(memory.get("open_tasks") or []),
            "constraints": list(memory.get("constraints") or []),
            "risks": list(memory.get("risks") or []),
            "unverified": list(memory.get("unverified") or []),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _append_unique(target: list[str], value: str, *, max_len: int = 280, cap: int = 40) -> None:
    clean = _normalize_ws(value)
    if not clean:
        return
    if len(clean) > max_len:
        clean = clean[: max_len - 3].rstrip() + "..."
    key = _norm_key(clean)
    if not key:
        return
    if any(_norm_key(x) == key for x in target):
        return
    target.append(clean)
    if len(target) > cap:
        del target[: len(target) - cap]


def extract_structured_memory(
    text: str,
    *,
    source: str = "reply",
    now: float | None = None,
) -> dict[str, Any]:
    """Deterministically extract structured memory slots from a text/report."""
    mem = empty_epoch_memory()
    if not text or not str(text).strip():
        return mem
    ts = float(now if now is not None else time.time())
    cur_section: str | None = None
    in_eval_table = False

    for raw_ln in str(text).splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        # Stop capturing a section once we hit a markdown table separator or evaluation header
        if ln.lower().startswith("cara menilai hasilnya"):
            cur_section = None
            in_eval_table = True
            continue
        if in_eval_table:
            if ln.startswith("|") or _TABLE_SEP_RE.match(ln):
                continue
            in_eval_table = False

        # Skip previously injected memory / hook / wrapper blocks to avoid self-recursion & noise
        if EPOCH_MEMORY_MARKER in ln or EPOCH_MEMORY_END_MARKER in ln:
            cur_section = None
            continue
        if _HOOK_NOISE_LINE_RE.search(ln):
            cur_section = None
            continue
        if _TELEMETRY_ROW_RE.match(ln):
            continue

        hm = _SECTION_HEADING_RE.match(ln)
        if hm:
            label = hm.group(1)
            rest = (hm.group(2) or "").strip()
            sec = _classify_section(label)
            cur_section = sec
            if sec and rest:
                content = f"{label}: {rest}" if sec in {"constraints", "decisions"} and not rest.startswith(label) else rest
                _add_to_section(mem, sec, content, source=source, ts=ts)
            elif sec == "verify" and rest:
                _extract_inline_facts(mem, rest)
            continue

        if _OTHER_HEADING_RE.match(ln) or (ln.startswith("#") and cur_section is not None):
            cur_section = None
            continue

        # Capture inline tagged proposals regardless of section
        if _PROPOSED_TAG_RE.search(ln):
            _add_idea(mem, _BULLET_PREFIX_RE.sub("", ln).strip(), source="proposed_tag", ts=ts)

        if cur_section in {"ideas", "decisions", "risks", "unverified", "open_tasks", "constraints"}:
            item = _BULLET_PREFIX_RE.sub("", ln).strip()
            if item and not _TABLE_SEP_RE.match(item) and not item.startswith("|"):
                _add_to_section(mem, cur_section, item, source=source, ts=ts)
        else:
            stripped_ln = _BULLET_PREFIX_RE.sub("", ln).strip()
            is_table_row = stripped_ln.startswith("|") or _TABLE_SEP_RE.match(stripped_ln)
            is_question = stripped_ln.endswith("?")
            if not is_table_row:
                if not is_question and _CONSTRAINT_INLINE_RE.search(stripped_ln):
                    _append_unique(mem["constraints"], stripped_ln, cap=DEFAULT_MAX_CONSTRAINTS)
                if not is_question and _DECISION_INLINE_RE.search(stripped_ln):
                    _append_unique(mem["decisions"], stripped_ln, cap=DEFAULT_MAX_DECISIONS)
                if not is_question and _OPEN_TASK_INLINE_RE.search(stripped_ln):
                    _append_unique(mem["open_tasks"], stripped_ln, cap=DEFAULT_MAX_OPEN_TASKS)
                if _IDEA_INLINE_RE.search(stripped_ln):
                    _add_idea(mem, stripped_ln, source=f"{source}_inline", ts=ts)

        _extract_inline_facts(mem, ln)

    return mem

def _add_idea(mem: dict[str, Any], text: str, *, source: str, ts: float, status: str = "open") -> None:
    clean = _normalize_ws(text)
    if not clean:
        return
    if clean.lower() in {"none", "tidak ada", "n/a", "-", "nil"}:
        return
    if len(clean) > 280:
        clean = clean[:277].rstrip() + "..."
    iid = _idea_id(clean)
    for existing in mem["ideas"]:
        if existing.get("id") == iid or _norm_key(existing.get("text", "")) == _norm_key(clean):
            return
    mem["ideas"].append({
        "id": iid,
        "text": clean,
        "source": source,
        "status": status if status in {"open", "done", "discarded"} else "open",
        "created_at": ts,
    })


def _add_to_section(mem: dict[str, Any], section: str, text: str, *, source: str, ts: float) -> None:
    clean = _normalize_ws(text)
    if not clean or clean.lower() in {"none", "tidak ada", "n/a", "-"}:
        return
    if section == "ideas":
        _add_idea(mem, clean, source=source, ts=ts)
    elif section == "decisions":
        _append_unique(mem["decisions"], clean, cap=DEFAULT_MAX_DECISIONS)
    elif section == "risks":
        _append_unique(mem["risks"], clean, cap=DEFAULT_MAX_RISKS)
    elif section == "unverified":
        _append_unique(mem["unverified"], clean, cap=DEFAULT_MAX_UNVERIFIED)
    elif section == "open_tasks":
        _append_unique(mem["open_tasks"], clean, cap=DEFAULT_MAX_OPEN_TASKS)
    elif section == "constraints":
        _append_unique(mem["constraints"], clean, cap=DEFAULT_MAX_CONSTRAINTS)


def _extract_inline_facts(mem: dict[str, Any], line: str) -> None:
    if _HOOK_NOISE_LINE_RE.search(line) or _TELEMETRY_ROW_RE.match(line):
        return
    for m in _HASH_RE.finditer(line):
        tok = m.group(1).lower()
        if _is_commit_hash(tok):
            _append_unique(mem["hashes"], tok, max_len=40, cap=DEFAULT_MAX_HASHES)
    clean_for_files = _MD_FILE_URI_RE.sub("()", line)
    for m in _FILE_PATH_RE.finditer(clean_for_files):
        tok = m.group(1).replace("\\", "/")
        if len(tok) >= 4:
            _append_unique(mem["files"], tok, max_len=160, cap=DEFAULT_MAX_FILES)
    is_tabbed_dump = "\t" in line
    ms_count = sum(1 for n in mem["numbers"] if _BARE_MS_RE.match(str(n)))
    for m in _UNIT_NUMBER_RE.finditer(line):
        tok = m.group(0)
        if _BARE_MS_RE.match(tok):
            if is_tabbed_dump or ms_count >= 3:
                continue
            ms_count += 1
        _append_unique(mem["numbers"], tok, max_len=48, cap=DEFAULT_MAX_NUMBERS)

def extract_memory_from_contents(
    contents: list[Any],
    *,
    expansion_proposals: list[dict[str, Any]] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Extract structured epoch memory from conversation ``contents`` and optional proposals."""
    ts = float(now if now is not None else time.time())
    merged = empty_epoch_memory()
    if isinstance(contents, list):
        for msg in contents:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "").strip().lower()
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict) or part.get("thought") is True:
                    continue
                txt = part.get("text")
                if not isinstance(txt, str) or not txt.strip():
                    continue
                if role == "model":
                    sub = extract_structured_memory(txt, source="model_reply", now=ts)
                    merged = merge_epoch_memory(merged, sub)
                elif role == "user":
                    # Extract user ideas, decisions, constraints (incl. soft negations), and open tasks
                    sub = extract_structured_memory(txt, source="user_msg", now=ts)
                    merged = merge_epoch_memory(merged, sub)
    if expansion_proposals:
        prop_mem = empty_epoch_memory()
        for prop in expansion_proposals:
            if not isinstance(prop, dict):
                continue
            title = str(prop.get("title") or "").strip()
            if not title:
                continue
            why = str(prop.get("why") or "").strip()
            raw_status = str(prop.get("status") or "open").strip().lower()
            status = "done" if raw_status == "done" else ("discarded" if raw_status in {"discarded", "rolled_back", "dropped"} else "open")
            label = f"{title}: {why}" if why else title
            _add_idea(prop_mem, label, source="expansion_proposal", ts=ts, status=status)
            for fp in (prop.get("files") or []):
                if isinstance(fp, str) and fp.strip():
                    _append_unique(prop_mem["files"], fp.strip().replace("\\", "/"), max_len=160, cap=DEFAULT_MAX_FILES)
        merged = merge_epoch_memory(merged, prop_mem)
    return merged


def merge_epoch_memory(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any] | None,
    *,
    max_open_ideas: int = DEFAULT_MAX_OPEN_IDEAS,
    max_resolved_ideas: int = DEFAULT_MAX_RESOLVED_IDEAS,
) -> dict[str, Any]:
    """Merge two structured memory dicts with dedup and bounded idea lifecycle."""
    out = empty_epoch_memory()
    base = existing if isinstance(existing, dict) else {}
    new = incoming if isinstance(incoming, dict) else {}

    field_caps = {
        "decisions": DEFAULT_MAX_DECISIONS,
        "numbers": DEFAULT_MAX_NUMBERS,
        "hashes": DEFAULT_MAX_HASHES,
        "files": DEFAULT_MAX_FILES,
        "open_tasks": DEFAULT_MAX_OPEN_TASKS,
        "constraints": DEFAULT_MAX_CONSTRAINTS,
        "risks": DEFAULT_MAX_RISKS,
        "unverified": DEFAULT_MAX_UNVERIFIED,
    }
    for field, cap in field_caps.items():
        for src in (base.get(field) or [], new.get(field) or []):
            if isinstance(src, list):
                for item in src:
                    if isinstance(item, str):
                        _append_unique(out[field], item, cap=cap)

    ideas_by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for src in (base.get("ideas") or [], new.get("ideas") or []):
        if not isinstance(src, list):
            continue
        for item in src:
            if isinstance(item, str):
                item = {"id": _idea_id(item), "text": item, "source": "legacy", "status": "open", "created_at": time.time()}
            if not isinstance(item, dict):
                continue
            txt = _normalize_ws(str(item.get("text") or ""))
            if not txt:
                continue
            k = _norm_key(txt)
            status = str(item.get("status") or "open").lower()
            if status not in {"open", "done", "discarded"}:
                status = "open"
            if k in ideas_by_key:
                # Preserve explicit resolved status (done/discarded) over open
                prev_status = ideas_by_key[k].get("status", "open")
                if prev_status == "open" and status in {"done", "discarded"}:
                    ideas_by_key[k]["status"] = status
                elif prev_status in {"done", "discarded"} and status == "done":
                    ideas_by_key[k]["status"] = "done"
                continue
            ideas_by_key[k] = {
                "id": str(item.get("id") or _idea_id(txt)),
                "text": txt[:280],
                "source": str(item.get("source") or "reply"),
                "status": status,
                "created_at": float(item.get("created_at") or time.time()),
            }
            if item.get("status_reason"):
                ideas_by_key[k]["status_reason"] = str(item["status_reason"])
            order.append(k)

    open_ideas = [ideas_by_key[k] for k in order if ideas_by_key[k]["status"] == "open"]
    resolved_ideas = [ideas_by_key[k] for k in order if ideas_by_key[k]["status"] in {"done", "discarded"}]

    # Enforce cap explicitly: overflow open ideas transition to 'discarded' with explicit reason
    eff_open_cap = max(1, int(max_open_ideas))
    if len(open_ideas) > eff_open_cap:
        overflow = open_ideas[: len(open_ideas) - eff_open_cap]
        open_ideas = open_ideas[-eff_open_cap:]
        for old_idea in overflow:
            old_idea["status"] = "discarded"
            old_idea["status_reason"] = "cap_overflow"
            resolved_ideas.append(old_idea)

    eff_res_cap = max(0, int(max_resolved_ideas))
    if len(resolved_ideas) > eff_res_cap:
        resolved_ideas = resolved_ideas[-eff_res_cap:] if eff_res_cap > 0 else []

    out["ideas"] = open_ideas + resolved_ideas
    ws_cwd = str(new.get("workspace_cwd") or base.get("workspace_cwd") or "").strip()
    if ws_cwd:
        out["workspace_cwd"] = ws_cwd
    src_sid = str(new.get("source_sid") or base.get("source_sid") or "").strip()
    if src_sid:
        out["source_sid"] = src_sid
    return out


def set_idea_status(
    memory: dict[str, Any],
    idea_ref: str,
    status: str,
    *,
    reason: str = "",
) -> bool:
    """Update an idea's lifecycle status ('open' | 'done' | 'discarded')."""
    if status not in {"open", "done", "discarded"}:
        raise ValueError(f"invalid idea status: {status}")
    ref_norm = _norm_key(idea_ref)
    for idea in memory.get("ideas") or []:
        if not isinstance(idea, dict):
            continue
        if idea.get("id") == idea_ref.strip() or ref_norm in _norm_key(idea.get("text", "")):
            idea["status"] = status
            if reason:
                idea["status_reason"] = reason
            return True
    return False


def has_meaningful_memory(memory: dict[str, Any] | None) -> bool:
    if not isinstance(memory, dict):
        return False
    return any(bool(memory.get(k)) for k in ("ideas", "decisions", "constraints", "hashes", "numbers", "open_tasks", "risks", "unverified"))


def verify_summary_grounding(summary_text: str, source_text: str) -> tuple[bool, dict[str, list[str]]]:
    """Gate verifikasi: every commit hash, metric number, and file path in ``summary_text``
    must appear verbatim (normalized) in ``source_text``.

    Returns ``(ok, report)`` where ``report`` lists any ungrounded items.
    """
    sum_txt = str(summary_text or "")
    src_txt = str(source_text or "")
    src_low = src_txt.lower()
    src_norm_num = re.sub(r"[,_\s]+", "", src_low)

    src_hashes = {m.group(1).lower() for m in _HASH_RE.finditer(src_txt) if _is_commit_hash(m.group(1))}
    src_paths = {_normalize_path(m.group(1)) for m in _FILE_PATH_RE.finditer(src_txt)}
    src_path_bases = {p.split(":", 1)[0].rsplit("/", 1)[-1] for p in src_paths}

    ungrounded_hashes: list[str] = []
    for m in _HASH_RE.finditer(sum_txt):
        tok = m.group(1).lower()
        if not _is_commit_hash(tok):
            continue
        matched = tok in src_hashes or any(h.startswith(tok) or tok.startswith(h) for h in src_hashes if min(len(h), len(tok)) >= 7)
        if not matched and tok not in ungrounded_hashes:
            ungrounded_hashes.append(tok)

    ungrounded_paths: list[str] = []
    for m in _FILE_PATH_RE.finditer(sum_txt):
        raw_p = m.group(1)
        norm_p = _normalize_path(raw_p)
        base = norm_p.split(":", 1)[0].rsplit("/", 1)[-1]
        if norm_p in src_paths or norm_p.split(":", 1)[0] in {p.split(":", 1)[0] for p in src_paths}:
            continue
        if base in src_path_bases and ":" not in norm_p:
            continue
        if raw_p not in ungrounded_paths:
            ungrounded_paths.append(raw_p)

    # Check significant numbers (decimals, comma-separated, 3+ digits, or unit-bearing numbers)
    ungrounded_numbers: list[str] = []
    seen_num: set[str] = set()
    # Skip tokens that are inside commit hashes or file:line references
    masked = _HASH_RE.sub(lambda hm: " " * len(hm.group(0)) if _is_commit_hash(hm.group(1)) else hm.group(0), sum_txt)
    masked = _FILE_PATH_RE.sub(lambda pm: " " * len(pm.group(0)), masked)
    for rx in (_UNIT_NUMBER_RE, _METRIC_NUMBER_RE):
        for m in rx.finditer(masked):
            raw_n = m.group(0).strip()
            norm_n = _normalize_number(raw_n)
            if not norm_n or norm_n in seen_num:
                continue
            digits_only = re.sub(r"[^0-9.]", "", norm_n)
            if not digits_only:
                continue
            seen_num.add(norm_n)
            # Check exact normalized form or digits-only form in source
            if norm_n in src_norm_num or digits_only in src_norm_num or raw_n.lower() in src_low:
                continue
            ungrounded_numbers.append(raw_n)

    ok = not (ungrounded_hashes or ungrounded_paths or ungrounded_numbers)
    return ok, {
        "ungrounded_hashes": ungrounded_hashes,
        "ungrounded_numbers": ungrounded_numbers,
        "ungrounded_paths": ungrounded_paths,
    }


def render_epoch_memory_block(
    memory: dict[str, Any],
    *,
    revision: int = 1,
    digest: str | None = None,
    max_chars: int = 6000,
) -> str:
    """Render a deterministic, byte-stable structured memory block.

    Ideas, decisions, and constraints are protected and prioritized over
    lower-priority notes when fitting ``max_chars``.
    """
    if not has_meaningful_memory(memory):
        return ""
    eff_digest = digest or compute_memory_digest(memory)
    header = f"{EPOCH_MEMORY_MARKER} rev={max(1, int(revision))} digest={eff_digest}]"
    footer = EPOCH_MEMORY_END_MARKER

    sections: list[tuple[str, list[str], bool]] = []
    # (title, items, protected)
    open_ideas = [
        f"- [open:{i.get('id', '')}] {i.get('text', '')}"
        for i in (memory.get("ideas") or [])
        if isinstance(i, dict) and i.get("status", "open") == "open"
    ]
    resolved_ideas = [
        f"- [{i.get('status')}:{i.get('id', '')}] {i.get('text', '')}"
        + (f" ({i['status_reason']})" if i.get("status_reason") else "")
        for i in (memory.get("ideas") or [])
        if isinstance(i, dict) and i.get("status") in {"done", "discarded"}
    ]
    if open_ideas:
        sections.append(("IDEAS (open):", open_ideas, True))
    if memory.get("decisions"):
        sections.append(("DECISIONS:", [f"- {x}" for x in memory["decisions"]], True))
    if memory.get("constraints"):
        sections.append(("CONSTRAINTS:", [f"- {x}" for x in memory["constraints"]], True))
    if memory.get("hashes"):
        sections.append(("COMMIT HASHES:", [", ".join(memory["hashes"])], True))
    if memory.get("numbers"):
        sections.append(("EXACT NUMBERS:", [", ".join(memory["numbers"])], True))
    if memory.get("files"):
        sections.append(("FILES:", [", ".join(memory["files"])], False))
    if memory.get("open_tasks"):
        sections.append(("OPEN TASKS:", [f"- {x}" for x in memory["open_tasks"]], False))
    if memory.get("unverified"):
        sections.append(("UNVERIFIED:", [f"- {x}" for x in memory["unverified"]], False))
    if memory.get("risks"):
        sections.append(("RISKS:", [f"- {x}" for x in memory["risks"]], False))
    if resolved_ideas:
        sections.append(("IDEAS (resolved):", resolved_ideas, False))

    budget = max(512, int(max_chars))
    overhead = len(header) + len(footer) + 2
    used = overhead
    rendered_sections: list[str] = []

    # First pass: always include protected sections (ideas, decisions, constraints, hashes, numbers)
    for title, items, protected in sections:
        if not protected:
            continue
        block = f"{title}\n" + "\n".join(items)
        rendered_sections.append(block)
        used += len(block) + 1

    # Second pass: include non-protected sections while budget allows
    for title, items, protected in sections:
        if protected:
            continue
        block_lines = [title]
        block_used = len(title)
        for item in items:
            if used + block_used + len(item) + 2 > budget:
                break
            block_lines.append(item)
            block_used += len(item) + 1
        if len(block_lines) > 1:
            block = "\n".join(block_lines)
            rendered_sections.append(block)
            used += len(block) + 1

    from frostbyte.native_summary import escape_native_footer_lines

    body = escape_native_footer_lines("\n".join(rendered_sections), footer)
    return f"{header}\n{body}\n{footer}"


_SLOT_FILL_FIELDS = ("ideas", "decisions", "open_tasks", "constraints", "risks", "unverified")
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def build_slot_fill_prompt(
    source_text: str,
    deterministic_memory: dict[str, Any] | None = None,
    *,
    max_source_chars: int = 8000,
) -> str:
    """Build a strict JSON slot-fill prompt for an optional flash-lite helper.

    The helper ONLY extracts missed structured slots from unheaded free prose;
    it is forbidden from writing free-form summaries or inventing facts.
    """
    clipped_src = str(source_text or "")[: max(200, int(max_source_chars))]
    existing = deterministic_memory if isinstance(deterministic_memory, dict) else empty_epoch_memory()
    existing_preview = {
        "ideas": [i.get("text", "") for i in (existing.get("ideas") or []) if isinstance(i, dict)],
        "decisions": list(existing.get("decisions") or []),
        "open_tasks": list(existing.get("open_tasks") or []),
        "constraints": list(existing.get("constraints") or []),
        "risks": list(existing.get("risks") or []),
        "unverified": list(existing.get("unverified") or []),
    }
    return (
        "Extract ONLY missing structured facts from unheaded free prose in SOURCE below. "
        "Do NOT write a free-form summary. Do NOT repeat items already listed in EXISTING. "
        "Copy every number, commit hash, and file path VERBATIM from SOURCE; never invent or round anything. "
        'Respond with valid JSON ONLY using exactly these keys: '
        '{"ideas": [], "decisions": [], "open_tasks": [], "constraints": [], "risks": [], "unverified": []}.\n\n'
        f"EXISTING:\n{json.dumps(existing_preview, ensure_ascii=False)}\n\n"
        f"SOURCE:\n{clipped_src}"
    )


def merge_verified_slot_fill(
    source_text: str,
    deterministic_memory: dict[str, Any] | None,
    raw_helper_json: str,
    *,
    max_open_ideas: int = DEFAULT_MAX_OPEN_IDEAS,
    max_resolved_ideas: int = DEFAULT_MAX_RESOLVED_IDEAS,
    now: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Parse helper JSON slot-fill output, gate every item via ``verify_summary_grounding``,
    and merge only grounded items into ``deterministic_memory``.
    """
    base = deterministic_memory if isinstance(deterministic_memory, dict) else empty_epoch_memory()
    cleaned = _CODE_FENCE_RE.sub("", str(raw_helper_json or "")).strip()
    stats: dict[str, Any] = {
        "parse_ok": False,
        "accepted": 0,
        "rejected": 0,
        "rejected_items": [],
    }
    if not cleaned:
        return merge_epoch_memory(base, None, max_open_ideas=max_open_ideas, max_resolved_ideas=max_resolved_ideas), stats

    try:
        payload = json.loads(cleaned)
    except (json.JSONDecodeError, ValueError):
        return merge_epoch_memory(base, None, max_open_ideas=max_open_ideas, max_resolved_ideas=max_resolved_ideas), stats
    if not isinstance(payload, dict):
        return merge_epoch_memory(base, None, max_open_ideas=max_open_ideas, max_resolved_ideas=max_resolved_ideas), stats

    stats["parse_ok"] = True
    ts = float(now if now is not None else time.time())
    incoming = empty_epoch_memory()

    for field in _SLOT_FILL_FIELDS:
        raw_items = payload.get(field)
        if not isinstance(raw_items, list):
            continue
        for raw_item in raw_items:
            if not isinstance(raw_item, str):
                continue
            item = _normalize_ws(raw_item)
            if not item:
                continue
            ok, rep = verify_summary_grounding(item, source_text)
            if not ok:
                stats["rejected"] += 1
                stats["rejected_items"].append({"field": field, "item": item[:160], "ungrounded": rep})
                continue
            _add_to_section(incoming, field, item, source="slot_fill_helper", ts=ts)
            stats["accepted"] += 1

    merged = merge_epoch_memory(
        base,
        incoming,
        max_open_ideas=max_open_ideas,
        max_resolved_ideas=max_resolved_ideas,
    )
    return merged, stats


def is_structured_report(text: str) -> bool:
    """Return True if ``text`` already contains recognized report headings.

    Used to skip optional LLM slot-fill on formatted reports so deterministic
    extraction runs with zero extra helper calls or tokens.
    """
    if not text or len(text) < 20:
        return False
    hits = 0
    for raw_ln in str(text).splitlines():
        hm = _SECTION_HEADING_RE.match(raw_ln.strip())
        if hm and _classify_section(hm.group(1)) in {
            "ideas",
            "decisions",
            "risks",
            "unverified",
            "open_tasks",
            "constraints",
            "verify",
        }:
            hits += 1
            if hits >= 2:
                return True
    return False


def collect_unextracted_free_text(
    contents: list[Any],
    *,
    min_chars: int = 24,
    max_total_chars: int = 4000,
) -> list[tuple[str, str]]:
    """Collect ``(text_hash, text)`` blocks of free user/model prose needing slot-fill.

    Skips structured reports, thoughts, already-injected epoch memory blocks,
    and trivial short acknowledgments.
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    used = 0
    if not isinstance(contents, list):
        return out
    for msg in contents:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role not in {"user", "model"}:
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict) or part.get("thought") is True:
                continue
            txt = part.get("text")
            if not isinstance(txt, str):
                continue
            clean = txt.strip()
            if len(clean) < max(8, int(min_chars)):
                continue
            if EPOCH_MEMORY_MARKER in clean or is_structured_report(clean):
                continue
            if len(clean) > max_total_chars:
                clean = clean[:max_total_chars]
            th = hashlib.sha256(f"{role}:{clean}".encode("utf-8")).hexdigest()[:24]
            if th in seen:
                continue
            if used + len(clean) > max_total_chars and out:
                break
            seen.add(th)
            out.append((th, f"[{role}] {clean}"))
            used += len(clean)
    return out


def run_slot_fill_with_cache(
    contents: list[Any],
    deterministic_memory: dict[str, Any],
    *,
    store: Any | None = None,
    slot_filler: Any | None = None,
    model: str = "gemini-3-flash",
    max_calls_per_epoch: int = 2,
    max_total_chars: int = 4000,
    max_open_ideas: int = DEFAULT_MAX_OPEN_IDEAS,
    max_resolved_ideas: int = DEFAULT_MAX_RESOLVED_IDEAS,
    now: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fill missed structured slots from free prose with persistent caching & fail-open safety.

    - Skips structured reports (0 helper calls, 0 tokens).
    - Checks ``store.get_slot_fill_cache(text_hash)`` before calling ``slot_filler``.
    - ``slot_filler(prompt)`` may return either a JSON string or a dict with
      ``{"text": str, "prompt_tokens": int, "output_tokens": int, "latency_ms": int}``.
    - Every candidate item MUST pass ``verify_summary_grounding`` before being merged.
    - Helper timeout/error fails open: returns deterministic memory untouched.
    """
    candidates = collect_unextracted_free_text(contents, max_total_chars=max_total_chars)
    metrics: dict[str, Any] = {
        "candidates": len(candidates),
        "cache_hits": 0,
        "calls": 0,
        "errors": 0,
        "accepted": 0,
        "rejected": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "latency_ms": 0,
    }
    if not candidates:
        return deterministic_memory, metrics

    merged = merge_epoch_memory(
        deterministic_memory,
        None,
        max_open_ideas=max_open_ideas,
        max_resolved_ideas=max_resolved_ideas,
    )
    uncached: list[tuple[str, str]] = []
    for th, block in candidates:
        cached = store.get_slot_fill_cache(th) if (store is not None and hasattr(store, "get_slot_fill_cache")) else None
        if isinstance(cached, dict) and isinstance(cached.get("slots_json"), str):
            metrics["cache_hits"] += 1
            merged, st = merge_verified_slot_fill(
                block,
                merged,
                cached["slots_json"],
                max_open_ideas=max_open_ideas,
                max_resolved_ideas=max_resolved_ideas,
                now=now,
            )
            metrics["accepted"] += int(st["accepted"])
            metrics["rejected"] += int(st["rejected"])
        else:
            uncached.append((th, block))

    if not uncached or slot_filler is None or max_calls_per_epoch <= 0:
        return merged, metrics

    # Batch uncached free text into bounded chunks up to max_calls_per_epoch
    chunk_text = "\n".join(b for _, b in uncached)[:max_total_chars]
    chunk_hash = hashlib.sha256(chunk_text.encode("utf-8")).hexdigest()[:24]
    cached_batch = store.get_slot_fill_cache(chunk_hash) if (store is not None and hasattr(store, "get_slot_fill_cache")) else None
    if isinstance(cached_batch, dict) and isinstance(cached_batch.get("slots_json"), str):
        metrics["cache_hits"] += 1
        merged, st = merge_verified_slot_fill(
            chunk_text,
            merged,
            cached_batch["slots_json"],
            max_open_ideas=max_open_ideas,
            max_resolved_ideas=max_resolved_ideas,
            now=now,
        )
        metrics["accepted"] += int(st["accepted"])
        metrics["rejected"] += int(st["rejected"])
        return merged, metrics

    prompt = build_slot_fill_prompt(chunk_text, merged, max_source_chars=max_total_chars)
    t0 = time.monotonic()
    try:
        raw_res = slot_filler(prompt)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        metrics["calls"] += 1
        if isinstance(raw_res, dict):
            raw_json = str(raw_res.get("text") or "")
            p_tok = int(raw_res.get("prompt_tokens") or 0)
            o_tok = int(raw_res.get("output_tokens") or 0)
            lat_ms = int(raw_res.get("latency_ms") or elapsed_ms)
        else:
            raw_json = str(raw_res or "")
            p_tok = 0
            o_tok = 0
            lat_ms = elapsed_ms
        metrics["prompt_tokens"] += p_tok
        metrics["output_tokens"] += o_tok
        metrics["latency_ms"] += lat_ms
        merged, st = merge_verified_slot_fill(
            chunk_text,
            merged,
            raw_json,
            max_open_ideas=max_open_ideas,
            max_resolved_ideas=max_resolved_ideas,
            now=now,
        )
        metrics["accepted"] += int(st["accepted"])
        metrics["rejected"] += int(st["rejected"])
        if st.get("parse_ok") and store is not None and hasattr(store, "put_slot_fill_cache"):
            # Cache only after successful parse; ungrounded items are stripped before caching?
            # Actually re-gating on read guarantees safety, and caching raw_json keeps exact audit.
            store.put_slot_fill_cache(
                chunk_hash,
                raw_json,
                model=model,
                prompt_tokens=p_tok,
                output_tokens=o_tok,
                latency_ms=lat_ms,
                now=now,
            )
    except Exception:
        # Fail-open: helper error/timeout never blocks the turn or drops existing memory.
        metrics["errors"] += 1
        metrics["latency_ms"] += int((time.monotonic() - t0) * 1000)
    return merged, metrics

