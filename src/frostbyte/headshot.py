"""Head-Shot Target Pack v2 — deterministic Turn-1 verified coordinates (Tier-1: 0 LLM tokens).

Thin orchestration/presentation layer built on top of the shared resolver primitives in
``tactical_briefing.py``, ``cbm_bridge.py``, ``symbol_reader.py``, and ``cbm_index.py``.

Design invariants:
- Tier-1 (explicit/session/diff/CBM hybrid) uses zero LLM calls; deterministic, bounded, fail-open.
- Optional Tier-2 Flash Lite fallback triggers ONLY on pure-conceptual/abstained inferred prompts
  with no explicit/session/diff anchors (strict JSON, disk/CBM verified, cached, fail-open).
- ``TARGETS [EXTRACTED]`` contains ONLY disk-verified coordinates (including explicit test files).
- ``CANDIDATES [INFERRED]`` is strictly separated (max 3, only when no EXTRACTED targets),
  never enters ``READ_NEXT`` or opt-in excerpts.
- Per-section byte budget guarantees ``TARGETS``, ``READ_NEXT``, ``TESTS``, ``VERIFY``, and
  the Gate #1 disclaimer remain intact; optional excerpts/advisory/invariants trim first.
- Excerpts are OFF by default (``FROSTBYTE_HEADSHOT_EXCERPTS=1`` opt-in) and always scrubbed.
- ``VERIFY`` uses a fixed safe pytest template only — never raw prompt/repo commands.
- Trusted dedupe record prevents hook+MITM double-injection without trusting ``<USER_REQUEST>``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence

from . import cbm_bridge, cbm_index, smart_router
from .collab_blackboard import file_flock
from .composite_tools import cap_utf8_bytes
from .dev_tools import _find_related_tests
from .symbol_reader import get_or_build_index, resolve_symbol
from .tactical_briefing import (
    _GENERIC_SYM_TOKENS,
    _IDENT_STOPWORDS,
    _find_files_defining_symbols,
    _is_test_rel,
    _split_ident_tokens,
    discover_known_files_fast,
    extract_explicit_code_anchors,
    extract_explicit_line_anchors,
    score_memory_invariants,
)

HEADSHOT_MARKER = "[FrostByte Head-Shot Target Pack"
_SAFE_TEST_PATH_RE = re.compile(r"^[A-Za-z0-9_./ -]+\.(?:py|pyi)$")
_MAX_EXCERPT_BYTES = 1024
_DEFAULT_DEADLINE_MS = 300.0
_DEDUPE_TTL_S = 180.0
_TIER2_CACHE_TTL_S = 1800.0
_TIER2_CACHE_MAX_ENTRIES = 256
_TIER2_DEFAULT_TIMEOUT_S = 3.5

_TIER2_CONCEPTUAL_RE = re.compile(
    r"(?:\b(?:kenapa|mengapa|bagaimana\s+(?:alur|cara\s+kerja)|di\s*mana\s+(?:kode|bagian|modul|file|fungsi|logika)|"
    r"why\s+(?:does|do|is|are|did|isn't|doesn't|won't)|how\s+(?:does|do)|where\s+(?:is|are)|"
    r"stuck|hanging|not\s+working|doesn't\s+work|won't\s+(?:start|wake|run|trigger|save))\b|"
    r"\b(?:tidak|nggak|ga|gak|tak)\s+(?:jalan|berjalan|bangun|muncul|bekerja|aktif|tersimpan|update|respon|merespon|keluar|masuk)\b)",
    re.IGNORECASE,
)

_TIER2_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "action": {"type": "STRING", "enum": ["select", "abstain"]},
        "targets": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "path": {"type": "STRING"},
                    "qualname": {"type": "STRING"},
                },
                "required": ["path"],
            },
        },
        "reason": {"type": "STRING"},
    },
    "required": ["action", "targets"],
}

_LOW_VALUE_SYMBOL_LEAVES = frozenset(
    {
        "__init__",
        "__repr__",
        "__str__",
        "__eq__",
        "__hash__",
        "__enter__",
        "__exit__",
        "__len__",
        "__iter__",
        "log_message",
        "valid",
        "inner",
        "wrapper",
        "_inner",
        "_wrap",
        "_utc_now_iso",
        "_now_iso",
        "now_iso",
    }
)
_CODE_INTENT_ACTION_RE = re.compile(
    r"\b(?:"
    r"fix|bug|bugs|error|errors|traceback|exception|crash|fail|failing|failed|broken|"
    r"refactor|implement|audit|debug|optimize|patch|regression|timeout|hang|hanging|"
    r"lock|deadlock|leak|race|hook|hooks|mcp|sqlite|pytest|benchmark|profile|cache|"
    r"token|tokens|budget|route|router|dedupe|dedup|parse|parser|schema|endpoint|api|"
    r"auth|login|oauth|migrate|migration|index|indexing|query|render|renderer|truncate|"
    r"truncation|worker|subprocess|spawn|pythonpath|manifest|config|cli|server|proxy|"
    r"mitm|pipeline|ledger|dashboard|blackboard|briefing|headshot|compactor|summarizer|"
    r"perbaiki|perbaikan|benahi|implementasi|optimasi|uji|gagal|macet|bocor|lambat|potong|"
    r"terpotong|simbol|fungsi|kelas|method|module|modul|script|skrip|endpoint|query"
    r")\b",
    re.IGNORECASE,
)
_CODE_TOKEN_SHAPE_RE = re.compile(
    r"(?:`[^`\n]{2,}`|"
    r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b|"
    r"\b[a-z]+[A-Z][A-Za-z0-9]+\b|"
    r"\b[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]+\b|"
    r"\b[\w.-]+\.(?:py|pyi|ts|tsx|js|jsx|go|rs|c|h|cc|cpp|hpp|java|kt|sql|json|toml|ya?ml|sh|ps1)\b|"
    r"\b(?:L?\d+\s*[-:]\s*L?\d+)\b)"
)
_SLASH_COMMAND_RE = re.compile(r"^\s*/[a-zA-Z0-9_-]+(?:\s|$)")
_CHAT_COORDINATION_RE = re.compile(
    r"(?:"
    r"\b(?:cek|check|baca|lihat|buka|pantau|tulis(?:\s+di)?|balas(?:\s+di)?|jawab(?:\s+di)?|"
    r"kirim(?:\s+ke)?|diskusi(?:\s+di)?|kembali(?:\s+ke)?|balik(?:\s+ke)?)\s+"
    r"(?:(?:di|ke)\s+)?"
    r"(?:reviewer\s+)?(?:ch+a+t+|caht)(?:\s+(?:reviewer|terbaru|baru))?\b"
    r"|\b(?:ch+a+t+|caht)\s+(?:terbaru|reviewer)\b"
    r"|\b(?:balasan|pesan|update)\s+(?:di\s+)?(?:ch+a+t+|caht)\b"
    r")",
    re.IGNORECASE,
)
_PROMPT_MENTIONS_TEST_RE = re.compile(
    r"\b(?:tests?|pytest|unittest|unit\s*test|regression\s*test)\b",
    re.IGNORECASE,
)
_SESSION_CONTINUATION_DIRECT_RE = re.compile(
    r"^\s*(?:"
    r"next(?:\s+apa(?:\s+lagi)?)?"
    r"|apa\s+selanjutnya"
    r"|selanjutnya\s+apa"
    r"|what(?:'s|s)?\s+next"
    r"|lanjut(?:kan)?(?:\s+.*)?"
    r"|teruskan(?:\s+.*)?"
    r"|continue(?:\s+.*)?"
    r"|proceed(?:\s+.*)?"
    r"|go\s+ahead(?:\s+.*)?"
    r"|do\s+it(?:\s+.*)?"
    r"|apply\s+it(?:\s+.*)?"
    r"|gas(?:kan)?"
    r"|silak(?:an|han)"
    r"|cek\s+lagi(?:\s+dong|\s+dulu)?"
    r"|audit\s+lagi(?:\s+dong|\s+dulu)?"
    r"|coba\s+lagi(?:\s+dong|\s+dulu)?"
    r"|ulang(?:i)?(?:\s+lagi|\s+dong|\s+dulu)?"
    r")\s*[?!.,]*\s*$",
    re.IGNORECASE,
)
_SESSION_CONTINUATION_ACK_RE = re.compile(
    r"^\s*(?:ya|iya|yes|yep|ok|oke|okay|siap|sip|setuju|boleh|acc)(?:[\s,!.:-]+(.*))?$",
    re.IGNORECASE,
)
_SESSION_CONTINUATION_ACTION_TOKENS = frozenset(
    {
        "kerjakan",
        "eksekusi",
        "terapkan",
        "lakukan",
        "jalankan",
        "selesaikan",
        "perbaiki",
        "benahi",
        "fix",
        "lanjut",
        "lanjutkan",
        "teruskan",
        "gas",
        "gaskan",
        "silakan",
        "silahkan",
    }
)
_SESSION_CONTINUATION_GENERIC_TOKENS = frozenset(
    {
        "ya",
        "iya",
        "yes",
        "yep",
        "ok",
        "oke",
        "okay",
        "siap",
        "sip",
        "setuju",
        "boleh",
        "acc",
        "yang",
        "tadi",
        "barusan",
        "ini",
        "itu",
        "semua",
        "semuanya",
        "saja",
        "aja",
        "dong",
        "deh",
        "sekarang",
        "langsung",
        "dulu",
        "lagi",
        "secara",
        "sempurna",
        "rapi",
        "bersih",
        "cepat",
        "penuh",
        "full",
        "it",
        "this",
        "that",
        "all",
        "now",
        "please",
        "pls",
        "tolong",
        "nomor",
        "no",
        "poin",
        "point",
        "tahap",
        "fase",
        "step",
        "bagian",
        "opsi",
        "option",
        "dan",
        "and",
        "ke",
        "di",
        "berikutnya",
        "selanjutnya",
        "berikut",
        "atas",
        "nya",
        "sana",
        "situ",
    }
)
_DIFF_HUNK_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,(\d+))?\s+@@")
_CODE_FILE_EXTS = frozenset(
    {
        ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
        ".go", ".rs", ".c", ".h", ".cc", ".cpp", ".hpp", ".java", ".kt",
        ".cs", ".rb", ".php", ".swift", ".scala", ".sql", ".sh", ".ps1",
        ".toml", ".yaml", ".yml", ".json",
    }
)


def _is_code_file_rel(rel: str) -> bool:
    return Path(str(rel or "")).suffix.lower() in _CODE_FILE_EXTS


def _parse_porcelain_v2_paths(stdout: str) -> tuple[list[str], list[str]]:
    """Parse ``git status --porcelain=v2`` into ``(tracked_changed, untracked_code)``."""
    tracked: list[str] = []
    untracked: list[str] = []
    seen: set[str] = set()
    for raw in (stdout or "").splitlines():
        path_val = ""
        is_untracked = False
        if raw.startswith("1 "):
            parts = raw.split(" ", 8)
            if len(parts) >= 9:
                path_val = parts[8].strip()
        elif raw.startswith("2 "):
            parts = raw.split(" ", 9)
            if len(parts) >= 10:
                path_val = parts[9].split("\t", 1)[0].strip()
        elif raw.startswith("u "):
            parts = raw.split(" ", 10)
            if len(parts) >= 11:
                path_val = parts[10].strip()
        elif raw.startswith("? "):
            path_val = raw[2:].strip()
            is_untracked = True
        if not path_val:
            continue
        if path_val.startswith('"') and path_val.endswith('"') and len(path_val) >= 2:
            path_val = path_val[1:-1]
        norm = path_val.replace("\\", "/").lstrip("./")
        if not norm or norm.endswith("/") or norm in seen:
            continue
        seen.add(norm)
        if is_untracked:
            if _is_code_file_rel(norm):
                untracked.append(norm)
        else:
            tracked.append(norm)
    return tracked, untracked


def _parse_unified0_diff_hunks(stdout: str) -> dict[str, list[tuple[int, int]]]:
    """Parse ``git diff -U0`` into ``{norm_rel: [(start_line, end_line), ...]}``."""
    hunks: dict[str, list[tuple[int, int]]] = {}
    cur_file = ""
    for line in (stdout or "").splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:].strip().replace("\\", "/").lstrip("./")
            continue
        if line.startswith("+++ "):
            cur_file = ""
            continue
        if not cur_file:
            continue
        m = _DIFF_HUNK_RE.match(line)
        if not m:
            continue
        start_ln = int(m.group(1))
        count = int(m.group(2)) if m.group(2) is not None else 1
        if start_ln <= 0:
            continue
        end_ln = start_ln + max(0, count - 1)
        bucket = hunks.setdefault(cur_file, [])
        if len(bucket) < 8:
            bucket.append((start_ln, end_ln))
    return hunks


def collect_workspace_git_activity(
    cwd: Path | str,
    *,
    extra_modified: Sequence[str] = (),
    timeout_sec: float = 0.35,
) -> dict[str, Any]:
    """Fast, fail-open snapshot of modified workspace files, diff hunks, and fingerprint."""
    empty = {"modified_files": [], "diff_hunks": {}, "diff_sig": ""}
    try:
        root = Path(cwd).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return empty
    if not root.is_dir():
        return empty

    tracked: list[str] = []
    untracked: list[str] = []
    has_git = False
    cur = root
    for _ in range(6):
        if (cur / ".git").exists():
            has_git = True
            break
        if cur.parent == cur:
            break
        cur = cur.parent

    if has_git:
        try:
            proc = subprocess.run(
                ["git", "status", "--porcelain=v2", "--untracked-files=normal"],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(0.15, float(timeout_sec)),
                check=False,
            )
            if proc.returncode == 0:
                tracked, untracked = _parse_porcelain_v2_paths(proc.stdout or "")
        except Exception:
            pass

    # Merge tracked + extra board modified files + untracked code files, code files first
    merged_raw: list[str] = []
    seen_m: set[str] = set()
    for src_list in (tracked, list(extra_modified), untracked):
        for raw_f in src_list:
            abs_p, norm_rel = _safe_contained_file(root, str(raw_f or ""))
            if abs_p is None or norm_rel in seen_m:
                continue
            seen_m.add(norm_rel)
            merged_raw.append(norm_rel)

    code_mod = [f for f in merged_raw if _is_code_file_rel(f) and not _is_test_rel(f)]
    test_mod = [f for f in merged_raw if _is_code_file_rel(f) and _is_test_rel(f)]
    other_mod = [f for f in merged_raw if not _is_code_file_rel(f)]
    modified_files = (code_mod + test_mod + other_mod)[:16]

    diff_hunks: dict[str, list[tuple[int, int]]] = {}
    diff_probe_files = [f for f in (code_mod + test_mod) if f in set(tracked)][:8]
    if has_git and diff_probe_files:
        for cmd in (
            ["git", "diff", "-U0", "--no-color", "--", *diff_probe_files],
            ["git", "diff", "--cached", "-U0", "--no-color", "--", *diff_probe_files],
        ):
            try:
                p_diff = subprocess.run(
                    cmd,
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=max(0.15, float(timeout_sec)),
                    check=False,
                )
                if p_diff.returncode == 0 and p_diff.stdout:
                    for rel_f, ranges in _parse_unified0_diff_hunks(p_diff.stdout).items():
                        bucket = diff_hunks.setdefault(rel_f, [])
                        for r in ranges:
                            if r not in bucket and len(bucket) < 8:
                                bucket.append(r)
            except Exception:
                pass

    sig_parts: list[str] = []
    for rel_f in sorted(modified_files):
        sig = _file_sig(root / rel_f)
        sig_parts.append(f"{rel_f}:{sig[0] if sig else 0}:{sig[1] if sig else 0}")
    diff_sig = (
        hashlib.sha256("|".join(sig_parts).encode("utf-8", errors="replace")).hexdigest()[:16]
        if sig_parts
        else ""
    )
    return {
        "modified_files": modified_files,
        "diff_hunks": diff_hunks,
        "diff_sig": diff_sig,
    }


def _is_low_value_symbol(qualname: str) -> bool:
    """Return True for boilerplate/dunder/nested local helpers that should not fill implicit slots."""
    q = str(qualname or "").strip()
    if not q:
        return True
    parts = [p for p in q.split(".") if p]
    if not parts:
        return True
    leaf = parts[-1]
    leaf_low = leaf.lower()
    if leaf_low in _LOW_VALUE_SYMBOL_LEAVES:
        return True
    if leaf_low.startswith("__") and leaf_low.endswith("__"):
        return True
    # Nested local functions/classes inside functions (e.g. make_handler._Handler.log_message, _cache.valid)
    if len(parts) >= 3:
        return True
    if len(parts) == 2 and (parts[0].startswith("_") or leaf_low in {"valid", "helper", "handler", "cb", "fn"}):
        return True
    return False


def _is_nested_private_test_symbol(path: str, qualname: str) -> bool:
    """Return True for nested private helpers inside test files (e.g. ``test_foo._fake_helper``)."""
    if not _is_test_rel(path):
        return False
    q = str(qualname or "").strip()
    if not q or "." not in q:
        return False
    parts = [p for p in q.split(".") if p]
    if len(parts) < 2:
        return False
    return any(p.startswith("_") for p in parts[1:])


def _is_chat_coordination_prompt(text: str) -> bool:
    """Return True for short meta/chat-coordination prompts (e.g. 'cek chat', 'baca chat', 'kembali ke chat reviewer')."""
    s = " ".join(str(text or "").strip().split())
    if not s or len(s) > 140 or len(s.split()) > 20:
        return False
    if _CODE_INTENT_ACTION_RE.search(s) or _CODE_TOKEN_SHAPE_RE.search(s):
        return False
    return bool(_CHAT_COORDINATION_RE.search(s))


def is_session_continuation_prompt(text: str) -> bool:
    """Opt-in gate: return True ONLY for clear active-work follow-up/continuation prompts.

    Explicitly excludes slash commands, chat-coordination prompts ('cek chat', 'baca chat',
    'cek chaat terbaru', 'kembali ke chat reviewer'), meta/opinion questions, and new
    domain-specific tasks.
    """
    s = " ".join(str(text or "").strip().split())
    if not s or len(s) > 120:
        return False
    if _SLASH_COMMAND_RE.match(s) or _is_chat_coordination_prompt(s):
        return False
    words = s.split()
    if len(words) > 12:
        return False
    if _SESSION_CONTINUATION_DIRECT_RE.match(s):
        return True
    ack_m = _SESSION_CONTINUATION_ACK_RE.match(s)
    if ack_m:
        tail = str(ack_m.group(1) or "").strip(" \t\r\n.,!?:;-")
        if not tail:
            return True
        if _SESSION_CONTINUATION_DIRECT_RE.match(tail):
            return True
        s = tail
    # Action-verb continuation (e.g. 'kerjakan', 'fix yang tadi', 'perbaiki semua',
    # '1 dan 2, kerjakan secara sempurna') — allow ONLY when all remaining tokens are
    # generic continuation/deictic/ordinal words (never hijack a new domain task like
    # 'fix login timeout error' or 'perbaiki perhitungan billing invoice').
    toks = [t.lower() for t in re.findall(r"[a-zA-Z0-9_]+", s)]
    if not toks:
        return False
    has_action = any(t in _SESSION_CONTINUATION_ACTION_TOKENS for t in toks)
    if not has_action:
        return False
    allowed = _SESSION_CONTINUATION_ACTION_TOKENS | _SESSION_CONTINUATION_GENERIC_TOKENS
    return all(t.isdigit() or t in allowed for t in toks)


def _filter_inferred_keywords(keywords: Sequence[str]) -> list[str]:
    """Drop generic EN/ID conversational tokens and pure numbers/hex hashes before inference."""
    blocked = cbm_bridge._ADVISORY_GENERIC_NAMES | cbm_bridge._INFERRED_STOPWORDS
    out: list[str] = []
    seen: set[str] = set()
    for kw in keywords:
        k = str(kw or "").strip().lower()
        if len(k) < 3 or k in blocked or k in seen:
            continue
        if k.isdigit() or (re.fullmatch(r"[0-9a-f]{6,}", k) and any(ch.isdigit() for ch in k)):
            continue
        seen.add(k)
        out.append(k)
    return out


def _has_code_intent(text: str, inferred_keywords: Sequence[str]) -> bool:
    """Return True if a targetless prompt shows concrete code/engineering intent."""
    if not inferred_keywords:
        return False
    if _CODE_TOKEN_SHAPE_RE.search(text):
        return True
    if _CODE_INTENT_ACTION_RE.search(text):
        return True
    return False
def headshot_enabled() -> bool:
    """Return True unless explicitly disabled via ``FROSTBYTE_HEADSHOT=0``."""
    raw = str(os.environ.get("FROSTBYTE_HEADSHOT") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def headshot_max_bytes() -> int:
    try:
        val = int(os.environ.get("FROSTBYTE_HEADSHOT_MAX_BYTES") or "3200")
    except ValueError:
        val = 3200
    return max(600, min(8192, val))


def headshot_max_targets() -> int:
    try:
        val = int(os.environ.get("FROSTBYTE_HEADSHOT_MAX_TARGETS") or "8")
    except ValueError:
        val = 8
    return max(1, min(16, val))


def headshot_excerpts_enabled() -> bool:
    """Default OFF; opt-in only via ``FROSTBYTE_HEADSHOT_EXCERPTS=1``."""
    raw = str(os.environ.get("FROSTBYTE_HEADSHOT_EXCERPTS") or "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def headshot_tier2_enabled(*, explicit: bool | None = None, has_custom_caller: bool = False) -> bool:
    """Return True when Tier-2 Flash Lite fallback is permitted.

    Enabled by default in production (opt-out via ``FROSTBYTE_HEADSHOT_TIER2=0``).
    Under ``pytest``, disabled unless explicitly opted in via ``explicit=True``,
    a custom ``tier2_caller``, or ``FROSTBYTE_HEADSHOT_TIER2=1``.
    """
    if explicit is not None:
        return bool(explicit)
    if has_custom_caller:
        return True
    raw = os.environ.get("FROSTBYTE_HEADSHOT_TIER2")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def headshot_tier2_model() -> str:
    return (
        str(os.environ.get("FROSTBYTE_HEADSHOT_TIER2_MODEL") or "").strip()
        or smart_router.DEFAULT_HELPER_ROUTER_MODEL
    )


def headshot_tier2_timeout_sec() -> float:
    raw = str(os.environ.get("FROSTBYTE_HEADSHOT_TIER2_TIMEOUT_SEC") or "").strip()
    try:
        val = float(raw) if raw else _TIER2_DEFAULT_TIMEOUT_S
    except ValueError:
        val = _TIER2_DEFAULT_TIMEOUT_S
    return max(1.0, min(4.0, val))

@dataclass
class HeadshotPack:
    targets: list[dict[str, Any]] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    tests: list[dict[str, Any]] = field(default_factory=list)
    verify_cmd: str = ""
    read_next_requests: list[dict[str, Any]] = field(default_factory=list)
    graph_advisory: dict[str, Any] = field(default_factory=dict)
    anchors: dict[str, Any] = field(default_factory=dict)
    invariants: list[str] = field(default_factory=list)
    file_sigs: dict[str, list[int]] = field(default_factory=dict)
    rendered: str = ""
    pack_hash: str = ""
    source: str = "none"
    latency_ms: int = 0
    truncated: bool = False
    graph_expanded: bool = False
    skipped_reason: str = ""
    session_diff_sig: str = ""
    inferred_telemetry: dict[str, Any] = field(default_factory=dict)

    @property
    def has_content(self) -> bool:
        return bool(self.rendered and (self.targets or self.candidates or self.tests))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_board_record(self, workspace: str, prompt_hash: str) -> dict[str, Any]:
        """Return a structured, bounded record for collab board persistence & follow-up reuse."""
        return {
            "workspace": cbm_bridge._norm_path_key(workspace),
            "prompt_hash": str(prompt_hash or ""),
            "pack_hash": self.pack_hash,
            "source": self.source,
            "anchors": self.anchors,
            "targets": self.targets[:10],
            "candidates": self.candidates[:4],
            "tests": self.tests[:4],
            "verify_cmd": self.verify_cmd,
            "read_next_requests": self.read_next_requests[:8],
            "graph_advisory": self.graph_advisory,
            "graph_expanded": self.graph_expanded,
            "invariants": self.invariants[:2],
            "file_sigs": self.file_sigs,
            "session_diff_sig": self.session_diff_sig,
            "rendered": self.rendered,
            "created_ts": time.time(),
        }


def _safe_contained_file(root: Path, rel_path: str) -> tuple[Path | None, str]:
    """Verify containment under *root* after ``resolve()`` and reject sensitive files."""
    rel = str(rel_path or "").replace("\\", "/").strip().lstrip("./")
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return None, ""
    try:
        root_res = root.resolve()
        abs_p = (root_res / rel).resolve()
        if not abs_p.is_relative_to(root_res):
            return None, ""
        norm_rel = abs_p.relative_to(root_res).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None, ""
    if not abs_p.is_file():
        return None, ""
    if smart_router.has_sensitive_file_hint(norm_rel):
        return None, ""
    return abs_p, norm_rel


def _file_sig(abs_p: Path) -> list[int] | None:
    try:
        st = abs_p.stat()
        return [int(st.st_mtime_ns), int(st.st_size)]
    except OSError:
        return None


def _read_lines_cached(
    abs_p: Path,
    rel: str,
    cache: dict[str, list[str] | None],
) -> list[str] | None:
    if rel in cache:
        return cache[rel]
    try:
        raw = abs_p.read_bytes()
        if len(raw) > 2_000_000:
            lines = None
        else:
            lines = raw.decode("utf-8", errors="replace").splitlines()
    except OSError:
        lines = None
    cache[rel] = lines
    return lines


def _format_verify_cmd(test_paths: Sequence[str]) -> str:
    """Build a strictly templated pytest verify command (no raw prompt/repo commands)."""
    safe_args: list[str] = []
    for tp in test_paths:
        norm = str(tp or "").replace("\\", "/").strip()
        if not norm or ".." in norm.split("/") or norm.startswith("/"):
            continue
        if not _SAFE_TEST_PATH_RE.match(norm):
            continue
        if any(ch in norm for ch in ('"', "'", ";", "&", "|", "$", "`", "\n", "\r")):
            continue
        safe_args.append(f'"{norm}"' if " " in norm else norm)
        if len(safe_args) >= 2:
            break
    if not safe_args:
        return ""
    return "python -m pytest -q " + " ".join(safe_args)


def _enclosing_symbol_for_line(abs_p: Path, line_no: int, *, rel_path: str = "") -> tuple[str, int, int, str]:
    """Return ``(qualname, start_line, end_line, kind)`` enclosing *line_no* on disk."""
    try:
        idx = get_or_build_index(abs_p)
    except Exception:
        return "", 0, 0, ""
    path_for_check = rel_path or abs_p.name
    best = None
    best_span = 10**9
    for sym in idx.symbols:
        if sym.start_line <= line_no <= sym.end_line:
            if _is_nested_private_test_symbol(path_for_check, str(sym.qualname)):
                continue
            span = sym.end_line - sym.start_line
            if span < best_span:
                best = sym
                best_span = span
    if best is not None:
        return str(best.qualname), int(best.start_line), int(best.end_line), str(best.kind)
    return "", 0, 0, ""


def _build_read_next_requests(targets: Sequence[Mapping[str, Any]], limit: int = 6) -> list[dict[str, Any]]:
    reqs: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int, int]] = set()
    has_anchored = any(
        str(t.get("reason") or "")
        in (
            "explicit_line_range",
            "explicit_symbol_cbm",
            "explicit_symbol_ast",
            "explicit_symbol_scan_ast",
        )
        for t in targets
    )
    for t in targets:
        if str(t.get("confidence") or "") != "EXTRACTED":
            continue
        if has_anchored and str(t.get("reason") or "") == "explicit_file":
            continue
        path = str(t.get("path") or "")
        qual = str(t.get("qualname") or "")
        s_ln = int(t.get("start_line") or 0)
        e_ln = int(t.get("end_line") or 0)
        if not path:
            continue
        if t.get("explicit_line_range") and s_ln > 0 and e_ln >= s_ln:
            req: dict[str, Any] = {"path": path, "start_line": s_ln, "end_line": e_ln}
            key = (path, "", s_ln, e_ln)
        elif qual:
            req = {"path": path, "symbol": qual}
            key = (path, qual, 0, 0)
        elif s_ln > 0 and e_ln >= s_ln:
            req = {"path": path, "start_line": s_ln, "end_line": min(e_ln, s_ln + 80)}
            key = (path, "", s_ln, req["end_line"])
        else:
            continue
        if key in seen:
            continue
        seen.add(key)
        reqs.append(req)
        if len(reqs) >= limit:
            break
    return reqs

def _build_optin_excerpts(
    root: Path,
    targets: Sequence[Mapping[str, Any]],
    lines_cache: dict[str, list[str] | None],
    *,
    max_bytes: int = _MAX_EXCERPT_BYTES,
) -> list[str]:
    blocks: list[str] = []
    used = 0
    for t in targets:
        if len(blocks) >= 2:
            break
        if not t.get("explicit_line_range") or str(t.get("confidence") or "") != "EXTRACTED":
            continue
        rel = str(t.get("path") or "")
        s_ln = int(t.get("start_line") or 0)
        e_ln = int(t.get("end_line") or 0)
        if not rel or s_ln <= 0 or e_ln < s_ln:
            continue
        abs_p, norm_rel = _safe_contained_file(root, rel)
        if abs_p is None:
            continue
        lines = _read_lines_cached(abs_p, norm_rel, lines_cache)
        if not lines or s_ln > len(lines):
            continue
        end_c = min(len(lines), e_ln, s_ln + 24)
        body_raw = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s_ln, end_c + 1))
        scrubbed, _ = smart_router.scrub_secrets(body_raw)
        snippet = f"--- {norm_rel}:L{s_ln}-L{end_c} ---\n{scrubbed}"
        sb = len(snippet.encode("utf-8", errors="replace"))
        if used + sb > max_bytes:
            rem = max_bytes - used
            if rem < 120:
                break
            snippet = cap_utf8_bytes(snippet, max_bytes=rem)
            sb = len(snippet.encode("utf-8", errors="replace"))
        blocks.append(snippet)
        used += sb + 1
    return blocks


def _render_pack(
    *,
    sid: str,
    source: str,
    targets: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    tests: list[dict[str, Any]],
    verify_cmd: str,
    read_next_requests: list[dict[str, Any]],
    graph_advisory: Mapping[str, Any],
    invariants: list[str],
    excerpts: list[str],
    max_bytes: int,
) -> tuple[str, bool]:
    """Render with per-section budgets so locked core sections remain intact.

    Never slices through the tail (``VERIFY`` / Gate #1 disclaimer) or mid-JSON
    in ``READ_NEXT``; instead sheds optional sections first, then trims trailing
    tests/targets/requests cleanly until within ``max_bytes``.
    """
    sid_part = f" | fb_sid={sid}" if sid else ""
    disclaimer_extracted = (
        "NOTE: Koordinat terverifikasi disk (non-eksklusif; abaikan bila tidak relevan). "
        "Pack ini BELUM mengkredit Gate #1 (ReadTracker) — panggil `fb_read_slices` di atas sebelum edit."
    )
    disclaimer_extracted_no_rn = (
        "NOTE: Koordinat terverifikasi disk (non-eksklusif; abaikan bila tidak relevan). "
        "Pack ini BELUM mengkredit Gate #1 (ReadTracker) — baca target yang relevan sebelum edit."
    )
    disclaimer_inferred = (
        "NOTE: Kandidat awal terverifikasi disk (non-eksklusif; abaikan bila tidak relevan). "
        "Pack ini BELUM mengkredit Gate #1 (ReadTracker) — baca target yang relevan sebelum edit."
    )

    def _utf8_len(s: str) -> int:
        return len(s.encode("utf-8", errors="replace"))

    def _fmt_item_line(item: Mapping[str, Any], tag: str, max_label_chars: int | None = None) -> str:
        path = str(item.get("path") or "")
        qual = str(item.get("qualname") or "")
        s_ln = int(item.get("start_line") or 0)
        e_ln = int(item.get("end_line") or 0)
        loc = f"(L{s_ln}-L{e_ln})" if s_ln > 0 else ""
        label = f"{path}::{qual}" if qual else path
        if max_label_chars is not None and len(label) > max_label_chars:
            keep = max(16, max_label_chars - 1)
            head_k = max(8, keep // 2)
            tail_k = max(8, keep - head_k)
            label = label[:head_k] + "…" + label[-tail_k:]
        return f"- {label} {loc} [{tag}]".strip()

    def _compose(
        cur_targets: list[dict[str, Any]],
        cur_candidates: list[dict[str, Any]],
        cur_read_next: list[dict[str, Any]],
        cur_tests: list[dict[str, Any]],
        cur_verify: str,
        cur_opt: list[str],
        *,
        max_label_chars: int | None = None,
    ) -> str:
        count_lbl = (
            f"targets={len(cur_targets)}"
            if cur_targets
            else f"candidates={len(cur_candidates)}"
        )
        header = f"{HEADSHOT_MARKER}{sid_part} | source={source} | {count_lbl}]"
        secs: list[str] = [header]
        if cur_targets:
            t_lines = ["TARGETS [EXTRACTED]:"]
            for t in cur_targets:
                t_lines.append(_fmt_item_line(t, "EXTRACTED", max_label_chars=max_label_chars))
            secs.append("\n".join(t_lines))
        elif cur_candidates:
            c_lines = ["CANDIDATES [INFERRED] (petunjuk awal, belum pasti):"]
            for c in cur_candidates:
                c_lines.append(_fmt_item_line(c, "INFERRED", max_label_chars=max_label_chars))
            secs.append("\n".join(c_lines))
        if cur_read_next:
            req_json = json.dumps(cur_read_next, ensure_ascii=False, separators=(",", ":"))
            secs.append(
                f"READ_NEXT (prioritized first batch): fb_read_slices(requests={req_json})"
            )
        if cur_tests:
            ts_items = [
                f"{t['path']}::{t['qualname']} (L{t['start_line']}-L{t['end_line']})"
                if t.get("qualname") and int(t.get("start_line") or 0) > 0
                else str(t["path"])
                for t in cur_tests
            ]
            secs.append("TESTS: " + "; ".join(ts_items))
        if cur_verify:
            secs.append(f"VERIFY: {cur_verify}")
        secs.extend(cur_opt)
        if cur_targets:
            secs.append(disclaimer_extracted if cur_read_next else disclaimer_extracted_no_rn)
        else:
            secs.append(disclaimer_inferred)
        return "\n".join(secs)

    # Optional sections ordered from highest to lowest priority; trimmed BEFORE locked sections.
    optional_sections: list[str] = []
    adv_txt = str(graph_advisory.get("rendered") or "").strip()
    if adv_txt and targets:
        optional_sections.append(f"GRAPH (advisory, 1-hop): {adv_txt}")
    if invariants:
        optional_sections.append("INVARIANTS: " + " ; ".join(invariants[:2]))
    if excerpts:
        optional_sections.append("EXCERPTS (opt-in, scrubbed):\n" + "\n".join(excerpts))

    cur_targets = list(targets)
    cur_candidates = list(candidates)
    cur_read_next = list(read_next_requests)
    cur_tests = list(tests)
    cur_verify = str(verify_cmd or "")
    truncated = False

    base_str = _compose(cur_targets, cur_candidates, cur_read_next, cur_tests, cur_verify, [])
    chosen_opt: list[str] = []
    if _utf8_len(base_str) <= max_bytes:
        for sec in optional_sections:
            cand_opt = [*chosen_opt, sec]
            cand_str = _compose(
                cur_targets, cur_candidates, cur_read_next, cur_tests, cur_verify, cand_opt
            )
            if _utf8_len(cand_str) <= max_bytes:
                chosen_opt = cand_opt
            else:
                truncated = True
        final_text = _compose(
            cur_targets, cur_candidates, cur_read_next, cur_tests, cur_verify, chosen_opt
        )
        return final_text, truncated

    # Locked core exceeded max_bytes: shed optional sections (already empty) and shrink cleanly
    # while keeping VERIFY, valid JSON READ_NEXT, and the Gate #1 disclaimer completely intact.
    truncated = True
    final_text = base_str

    # 1. Trim TESTS entries from tail (keep VERIFY command intact if possible)
    while _utf8_len(final_text) > max_bytes and cur_tests:
        cur_tests.pop()
        final_text = _compose(cur_targets, cur_candidates, cur_read_next, cur_tests, cur_verify, [])

    # 2. Trim trailing TARGETS / CANDIDATES and paired READ_NEXT entries down to 1
    while _utf8_len(final_text) > max_bytes and len(cur_targets) > 1:
        cur_targets.pop()
        if len(cur_read_next) > len(cur_targets):
            cur_read_next = cur_read_next[: len(cur_targets)]
        final_text = _compose(cur_targets, cur_candidates, cur_read_next, cur_tests, cur_verify, [])

    while _utf8_len(final_text) > max_bytes and len(cur_candidates) > 1:
        cur_candidates.pop()
        final_text = _compose(cur_targets, cur_candidates, cur_read_next, cur_tests, cur_verify, [])

    # 3. Trim remaining READ_NEXT entries down to 1, then 0 if still over budget
    while _utf8_len(final_text) > max_bytes and cur_read_next:
        cur_read_next.pop()
        final_text = _compose(cur_targets, cur_candidates, cur_read_next, cur_tests, cur_verify, [])

    # 4. If a single ultra-long target path/qualname still exceeds max_bytes, compact its display label
    if _utf8_len(final_text) > max_bytes:
        for cap_lbl in (160, 96, 48):
            final_text = _compose(
                cur_targets,
                cur_candidates,
                cur_read_next,
                cur_tests,
                cur_verify,
                [],
                max_label_chars=cap_lbl,
            )
            if _utf8_len(final_text) <= max_bytes:
                break

    # 5. Last resort if VERIFY itself is huge on an extreme tiny max_bytes: drop VERIFY before disclaimer
    if _utf8_len(final_text) > max_bytes and cur_verify:
        cur_verify = ""
        final_text = _compose(
            cur_targets,
            cur_candidates,
            cur_read_next,
            cur_tests,
            cur_verify,
            [],
            max_label_chars=48,
        )

    if _utf8_len(final_text) > max_bytes:
        # Only reachable for pathological tiny max_bytes (< ~300 B)
        final_text = cap_utf8_bytes(final_text, max_bytes=max_bytes)

    return final_text, truncated

def _compute_pack_hash(
    targets: Sequence[Mapping[str, Any]],
    candidates: Sequence[Mapping[str, Any]],
    tests: Sequence[Mapping[str, Any]],
    verify_cmd: str,
) -> str:
    payload = {
        "t": [(t.get("path"), t.get("qualname"), t.get("start_line"), t.get("end_line")) for t in targets],
        "c": [(c.get("path"), c.get("qualname"), c.get("start_line")) for c in candidates],
        "ts": [t.get("path") for t in tests],
        "v": verify_cmd,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def validate_cached_headshot_pack(
    pack_rec: Mapping[str, Any] | None,
    cwd: Path | str,
) -> bool:
    """Return True if every target file signature in *pack_rec* still matches disk."""
    if not isinstance(pack_rec, Mapping) or not pack_rec.get("rendered"):
        return False
    root = Path(cwd).expanduser().resolve()
    rec_ws = str(pack_rec.get("workspace") or "")
    if rec_ws and rec_ws != cbm_bridge._norm_path_key(root):
        return False
    sigs = pack_rec.get("file_sigs")
    if not isinstance(sigs, Mapping) or not sigs:
        return bool(pack_rec.get("targets") or pack_rec.get("candidates"))
    for rel, expected in sigs.items():
        abs_p, _ = _safe_contained_file(root, str(rel))
        if abs_p is None:
            return False
        cur = _file_sig(abs_p)
        if cur is None or not isinstance(expected, (list, tuple)) or list(cur) != list(expected):
            return False
    return True


def _tier2_cache_paths(data_dir: Path | str | None = None) -> tuple[Path, Path]:
    ddir = cbm_index.resolve_cbm_index_data_dir(data_dir)
    return ddir / "headshot_tier2_cache.json", ddir / ".headshot_tier2_cache.lock"


def _load_tier2_cache(cache_key: str, *, data_dir: Path | str | None = None) -> dict[str, Any] | None:
    cpath, _ = _tier2_cache_paths(data_dir)
    if not cpath.is_file():
        return None
    try:
        raw = json.loads(cpath.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(raw, dict):
            return None
        entry = raw.get(cache_key)
        if not isinstance(entry, dict):
            return None
        ts = float(entry.get("ts") or 0.0)
        if ts <= 0.0 or (time.time() - ts) > _TIER2_CACHE_TTL_S:
            return None
        action = str(entry.get("action") or "").strip().lower()
        if action not in ("select", "abstain"):
            return None
        tlist = entry.get("targets")
        if not isinstance(tlist, list):
            return None
        return entry
    except Exception:
        return None


def _save_tier2_cache(
    cache_key: str,
    entry: dict[str, Any],
    *,
    data_dir: Path | str | None = None,
) -> None:
    try:
        cpath, lock_path = _tier2_cache_paths(data_dir)
        cpath.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        with file_flock(lock_path, timeout_sec=0.8):
            entries: dict[str, Any] = {}
            if cpath.is_file():
                try:
                    raw = json.loads(cpath.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(raw, dict):
                        entries = raw
                except Exception:
                    entries = {}
            entries = {
                k: v
                for k, v in entries.items()
                if isinstance(v, dict) and (now - float(v.get("ts") or 0.0)) <= _TIER2_CACHE_TTL_S
            }
            entries[cache_key] = {**entry, "ts": now}
            if len(entries) > _TIER2_CACHE_MAX_ENTRIES:
                keys_sorted = sorted(
                    entries.keys(),
                    key=lambda k: float((entries.get(k) or {}).get("ts") or 0.0),
                )
                for old_k in keys_sorted[:-_TIER2_CACHE_MAX_ENTRIES]:
                    entries.pop(old_k, None)
            tmp = cpath.parent / f".headshot_tier2.{os.getpid()}.{time.time_ns()}.tmp"
            try:
                tmp.write_text(json.dumps(entries, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                os.replace(tmp, cpath)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
    except Exception:
        pass


def _build_fallback_tier2_manifest(
    root: Path,
    norm_known: Sequence[str],
    *,
    max_modules: int = 120,
    max_chars: int = 10000,
) -> tuple[str, str]:
    entries: list[tuple[str, list[str]]] = []
    for rel in norm_known[:400]:
        if len(entries) >= max_modules:
            break
        if _is_test_rel(rel):
            continue
        abs_p, norm_rel = _safe_contained_file(root, rel)
        if abs_p is None:
            continue
        syms: list[str] = []
        try:
            idx = get_or_build_index(abs_p)
            for s in idx.symbols:
                if _is_low_value_symbol(s.qualname):
                    continue
                if s.qualname not in syms:
                    syms.append(s.qualname)
                if len(syms) >= 2:
                    break
        except Exception:
            pass
        entries.append((norm_rel, syms))

    if not entries:
        return "", ""

    lines: list[str] = ["MODULES:"]
    cur_len = len(lines[0]) + 1
    total_entries = len(entries)
    for idx_e, (norm_rel, syms) in enumerate(entries):
        rem = max(1, total_entries - idx_e)
        per_mod = (max_chars - cur_len) // rem
        full_ln = f"- {norm_rel}: " + ", ".join(syms) if syms else f"- {norm_rel}"
        compact_ln = f"- {norm_rel}: {syms[0]}" if syms else f"- {norm_rel}"
        path_ln = f"- {norm_rel}"
        chosen: str | None = None
        if per_mod >= 72 and cur_len + len(full_ln) + 1 <= max_chars:
            chosen = full_ln
        elif per_mod >= 44 and cur_len + len(compact_ln) + 1 <= max_chars:
            chosen = compact_ln
        elif cur_len + len(path_ln) + 1 <= max_chars:
            chosen = path_ln
        if chosen is None:
            break
        lines.append(chosen)
        cur_len += len(chosen) + 1
    if len(lines) <= 1:
        return "", ""
    m_txt = "\n".join(lines)
    m_hash = hashlib.sha256(m_txt.encode("utf-8", errors="replace")).hexdigest()[:16]
    return m_txt, m_hash


def _verify_tier2_targets(
    root: Path,
    raw_targets: Sequence[Any],
    *,
    max_items: int,
) -> tuple[list[dict[str, Any]], int]:
    """Validate Tier-2 LLM target suggestions strictly against CBM and disk AST (0 hallucinations)."""
    verified: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    rejected = 0
    cap = max(1, min(3, int(max_items)))

    for item in raw_targets[:6]:
        if len(verified) >= cap:
            break
        rel_raw = ""
        qual_raw = ""
        if isinstance(item, Mapping):
            rel_raw = str(item.get("path") or "").strip()
            qual_raw = str(item.get("qualname") or "").strip()
        elif isinstance(item, str):
            s = item.strip()
            if "::" in s:
                rel_raw, qual_raw = s.split("::", 1)
                rel_raw = rel_raw.strip()
                qual_raw = qual_raw.strip()
            else:
                rel_raw = s
        else:
            rejected += 1
            continue

        if "::" in rel_raw and not qual_raw:
            rel_raw, qual_raw = rel_raw.split("::", 1)
            rel_raw = rel_raw.strip()
            qual_raw = qual_raw.strip()

        if not rel_raw:
            rejected += 1
            continue
        abs_p, norm_rel = _safe_contained_file(root, rel_raw)
        if abs_p is None or _is_test_rel(norm_rel):
            rejected += 1
            continue

        resolved = cbm_bridge.resolve_cbm_symbol_target(root, norm_rel, qual_raw)
        if resolved is None:
            try:
                idx = get_or_build_index(abs_p)
            except Exception:
                idx = None
            if idx is not None and idx.symbols:
                picked = None
                if qual_raw:
                    q_low = qual_raw.lower()
                    for sym in idx.symbols:
                        sq = sym.qualname
                        if sq == qual_raw or sq.endswith("." + qual_raw) or sq.lower() == q_low:
                            picked = sym
                            break
                else:
                    for sym in idx.symbols:
                        if not _is_low_value_symbol(sym.qualname):
                            picked = sym
                            break
                if picked is not None:
                    resolved = {
                        "path": norm_rel,
                        "qualname": picked.qualname,
                        "start_line": int(picked.start_line),
                        "end_line": int(picked.end_line),
                        "confidence": "INFERRED",
                        "via": "ast_tier2_verified",
                    }

        if resolved is None:
            rejected += 1
            continue

        key = (str(resolved["path"]), str(resolved.get("qualname") or ""))
        if key in seen:
            continue
        seen.add(key)
        verified.append(resolved)

    return verified, rejected


def _should_trigger_tier2(
    *,
    intent_text: str,
    has_intent: bool,
    session_context_active: bool,
    cbm_abstained: bool,
    candidates: Sequence[Mapping[str, Any]],
    inferred_telemetry: Mapping[str, Any],
) -> str:
    """Decide whether to invoke Tier-2 Flash Lite fallback (returns trigger reason or '')."""
    if session_context_active:
        return ""
    stripped = str(intent_text or "").strip()
    if len(stripped) < 16 or len(stripped.split()) < 3:
        return ""
    conceptual_hit = bool(_TIER2_CONCEPTUAL_RE.search(stripped))
    if not has_intent and not conceptual_hit:
        return ""

    if cbm_abstained:
        ab_rsn = str(inferred_telemetry.get("abstain_reason") or "").strip()
        if ab_rsn == "no_query_tokens" and not conceptual_hit:
            return ""
        return f"tier1_abstained:{ab_rsn}" if ab_rsn else "tier1_abstained"

    if not candidates:
        return "tier1_empty"

    margin = float(inferred_telemetry.get("margin") or 0.0)
    unk = float(inferred_telemetry.get("unknown_token_ratio") or 0.0)
    top_ns = int(inferred_telemetry.get("top_ns_hits") or 0)
    if margin < 0.16 and (unk >= 0.55 or top_ns == 0):
        return "tier1_low_margin_conceptual"
    return ""


def _resolve_tier2_flash_lite(
    root: Path,
    prompt_text: str,
    *,
    norm_known: Sequence[str],
    max_inferred: int,
    inferred_telemetry: dict[str, Any],
    trigger_reason: str,
    mitm_dir: Path | str | None,
    timeout_sec: float | None = None,
    model: str | None = None,
    tier2_caller: Callable[..., dict[str, Any] | None] | None = None,
    cache_data_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Run Tier-2 Gemini 3.5 Flash Lite semantic target selector (strict JSON, verified, fail-open)."""
    t0 = time.perf_counter()
    eff_model = str(model or headshot_tier2_model()).strip() or smart_router.DEFAULT_HELPER_ROUTER_MODEL
    eff_timeout = (
        max(0.2, min(4.0, float(timeout_sec)))
        if timeout_sec is not None
        else headshot_tier2_timeout_sec()
    )

    inferred_telemetry["tier2_attempted"] = True
    inferred_telemetry["tier2_trigger"] = trigger_reason
    inferred_telemetry["tier2_model"] = eff_model
    inferred_telemetry["tier2_accepted"] = 0
    inferred_telemetry["tier2_rejected"] = 0

    def _finish(status: str, out: list[dict[str, Any]], rejected: int = 0) -> list[dict[str, Any]]:
        inferred_telemetry["tier2_status"] = status
        inferred_telemetry["tier2_accepted"] = len(out)
        inferred_telemetry["tier2_rejected"] = int(rejected)
        inferred_telemetry["tier2_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        return out

    top_hints = inferred_telemetry.get("tier1_hints")
    hints_list = top_hints if isinstance(top_hints, list) else None
    manifest_txt, manifest_hash = cbm_bridge.build_cbm_tier2_manifest(
        root,
        max_modules=180,
        max_symbols_per_module=2,
        top_hints=hints_list,
        max_chars=14000,
    )
    if not manifest_txt:
        manifest_txt, manifest_hash = _build_fallback_tier2_manifest(root, norm_known)
    if not manifest_txt:
        return _finish("no_manifest", [])

    ws_norm = cbm_bridge._norm_path_key(root)
    p_hash = normalize_prompt_hash(prompt_text)
    cache_key = f"{ws_norm}::{manifest_hash}::{p_hash}"

    cap = max(1, min(2, int(max_inferred)))
    cached = _load_tier2_cache(cache_key, data_dir=cache_data_dir)
    if cached is not None:
        if cached.get("action") == "abstain":
            return _finish("cache_hit_abstain", [])
        verified_c, rej_c = _verify_tier2_targets(root, cached.get("targets") or [], max_items=cap)
        if verified_c:
            return _finish("cache_hit", verified_c, rejected=rej_c)

    resolved_mitm_dir: Path | None = None
    if mitm_dir is not None:
        resolved_mitm_dir = Path(mitm_dir)
    else:
        env_m = str(os.environ.get("FROSTBYTE_MITM_DIR") or "").strip()
        if env_m:
            resolved_mitm_dir = Path(env_m).expanduser().resolve()
        else:
            try:
                from .config import Config

                resolved_mitm_dir = Config.from_env().data_dir / "mitm"
            except Exception:
                resolved_mitm_dir = None

    clipped_prompt = " ".join(str(prompt_text or "").split())[:1000]
    llm_prompt = (
        "You are a fast, high-precision code-target locator for a software repository.\n"
        f"Given the USER PROMPT (may be Indonesian, English, or conceptual) and the REPO MANIFEST below, "
        f"select at most {cap} highest-confidence existing file path + symbol qualname targets from the manifest.\n"
        "STRICT RULES:\n"
        "- Prefer 1 primary target unless a second module is directly responsible for the same mechanism.\n"
        "- NEVER pad with tangential, UI/dashboard, or loosely related modules just to fill slots.\n"
        "- ONLY choose paths and symbol qualnames that appear in the manifest. NEVER invent or guess paths/symbols.\n"
        "- If the prompt is conversational, off-topic, too vague, or does not clearly map to any module in the manifest, "
        'return {"action":"abstain","targets":[],"reason":"..."}.\n'
        "- Respond with strict JSON matching the schema.\n\n"
        f"USER PROMPT:\n{clipped_prompt}\n\n"
        f"REPO MANIFEST:\n{manifest_txt}\n"
    )

    caller_fn = tier2_caller if tier2_caller is not None else smart_router.call_helper_llm_json
    err_box: dict[str, str] = {}
    try:
        raw_resp = caller_fn(
            llm_prompt,
            mitm_dir=resolved_mitm_dir,
            timeout_sec=eff_timeout,
            helper_model=eff_model,
            max_tokens=256,
            response_schema=_TIER2_RESPONSE_SCHEMA,
            error_out=err_box,
            thinking_level="MINIMAL",
        )
    except TimeoutError:
        return _finish("timeout", [])
    except Exception as exc:
        if "timed out" in str(exc).lower() or "timeout" in type(exc).__name__.lower():
            return _finish("timeout", [])
        return _finish("error", [])

    if raw_resp is None:
        err_code = str(err_box.get("error") or "").strip().lower()
        if "timeout" in err_code or "timed out" in err_code:
            return _finish("timeout", [])
        if err_code in ("no_auth", "no_mitm_dir", "no_url"):
            return _finish("no_auth", [])
        if "json" in err_code or "parse" in err_code:
            return _finish("malformed_json", [])
        return _finish("error", [])

    if not isinstance(raw_resp, Mapping):
        return _finish("malformed_json", [])

    action = str(raw_resp.get("action") or "").strip().lower()
    raw_targets = raw_resp.get("targets")
    if action not in ("select", "abstain") or not isinstance(raw_targets, list):
        return _finish("malformed_json", [])

    if action == "abstain" or not raw_targets:
        _save_tier2_cache(
            cache_key,
            {"action": "abstain", "targets": [], "model": eff_model},
            data_dir=cache_data_dir,
        )
        return _finish("abstained", [])

    verified, rejected = _verify_tier2_targets(root, raw_targets, max_items=cap)
    if not verified:
        return _finish("all_rejected", [], rejected=rejected)

    _save_tier2_cache(
        cache_key,
        {
            "action": "select",
            "targets": [{"path": v["path"], "qualname": v.get("qualname") or ""} for v in verified],
            "model": eff_model,
        },
        data_dir=cache_data_dir,
    )
    return _finish("accepted", verified, rejected=rejected)


def build_headshot_pack(
    prompt: str,
    cwd: Path | str,
    *,
    known_files: Sequence[str] | None = None,
    max_bytes: int | None = None,
    max_targets: int | None = None,
    max_tests: int = 3,
    max_inferred: int = 3,
    excerpts_enabled: bool | None = None,
    sid: str = "",
    explicit_workspace: bool = False,
    auto_index_cbm: bool = True,
    structured_anchors: Mapping[str, Any] | None = None,
    session_context: Mapping[str, Any] | None = None,
    memory_facts: Sequence[str] = (),
    memory_constraints: Sequence[str] = (),
    deadline_ms: float = _DEFAULT_DEADLINE_MS,
    mitm_dir: Path | str | None = None,
    enable_tier2: bool | None = None,
    tier2_timeout_sec: float | None = None,
    tier2_model: str | None = None,
    tier2_caller: Callable[..., dict[str, Any] | None] | None = None,
    tier2_cache_dir: Path | str | None = None,
) -> HeadshotPack:
    """Build a disk-verified Head-Shot Target Pack (Tier-1 local deterministic + optional Tier-2 Flash Lite)."""
    t0 = time.perf_counter()
    budget_bytes = headshot_max_bytes() if max_bytes is None else max(400, int(max_bytes))
    target_cap = headshot_max_targets() if max_targets is None else max(1, int(max_targets))
    want_excerpts = headshot_excerpts_enabled() if excerpts_enabled is None else bool(excerpts_enabled)

    def _elapsed_ms() -> int:
        return int((time.perf_counter() - t0) * 1000)

    def _past_deadline() -> bool:
        return deadline_ms > 0 and ((time.perf_counter() - t0) * 1000.0) > deadline_ms

    text = str(prompt or "").strip()
    if not text and not structured_anchors and not session_context:
        return HeadshotPack(skipped_reason="empty_prompt", latency_ms=_elapsed_ms())
    if text and not structured_anchors and _SLASH_COMMAND_RE.match(text):
        return HeadshotPack(source="none", skipped_reason="conversational_or_low_signal", latency_ms=_elapsed_ms())

    try:
        root = Path(cwd).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return HeadshotPack(skipped_reason="invalid_cwd", latency_ms=_elapsed_ms())
    if not root.is_dir():
        return HeadshotPack(skipped_reason="missing_cwd", latency_ms=_elapsed_ms())

    if auto_index_cbm and explicit_workspace:
        try:
            cbm_index.ensure_workspace_indexed(root, explicit=True)
        except Exception:
            pass

    if known_files is None:
        norm_known = discover_known_files_fast(root, limit=2000)
    else:
        norm_known = [str(f).replace("\\", "/").lstrip("./") for f in known_files if str(f or "").strip()]

    # 1. Extract anchors from FULL prompt (or reuse structured_anchors on follow-up re-resolve)
    if isinstance(structured_anchors, Mapping) and (
        structured_anchors.get("line_ranges")
        or structured_anchors.get("files")
        or structured_anchors.get("symbols")
    ):
        line_anchors = [dict(a) for a in (structured_anchors.get("line_ranges") or []) if isinstance(a, Mapping)]
        explicit_files = [str(f) for f in (structured_anchors.get("files") or []) if str(f or "").strip()]
        explicit_syms = [str(s) for s in (structured_anchors.get("symbols") or []) if str(s or "").strip()]
        keywords = [str(k) for k in (structured_anchors.get("keywords") or []) if str(k or "").strip()]
    else:
        line_anchors = extract_explicit_line_anchors(text, norm_known, root=root)
        explicit_files, explicit_syms = extract_explicit_code_anchors(text, norm_known)
        for la in line_anchors:
            lp = str(la.get("path") or "")
            if lp and lp not in explicit_files:
                explicit_files.append(lp)
        raw_toks = _split_ident_tokens(text)
        keywords = _filter_inferred_keywords(
            [
                tok for tok in dict.fromkeys(raw_toks)
                if len(tok) >= 3
                and tok not in _IDENT_STOPWORDS
                and tok not in _GENERIC_SYM_TOKENS
            ]
        )

    # Containment + sensitive filter on all explicit files and line anchors
    verified_line_anchors: list[dict[str, Any]] = []
    for la in line_anchors:
        abs_p, norm_rel = _safe_contained_file(root, str(la.get("path") or ""))
        if abs_p is not None:
            verified_line_anchors.append({**la, "path": norm_rel})

    verified_explicit_files: list[str] = []
    for ef in explicit_files:
        abs_p, norm_rel = _safe_contained_file(root, ef)
        if abs_p is not None and norm_rel not in verified_explicit_files:
            verified_explicit_files.append(norm_rel)

    # 1B. Session-context activation (STRICT OPT-IN continuation only):
    # Carry over verified active goal + modified/touched files + diff hunks ONLY when the
    # prompt is an explicit work-continuation follow-up ('Next apa?', 'lanjut', 'kerjakan',
    # 'fix yang tadi', 'ya/oke' work confirmation) or an explicit mid-task refresh.
    # Never carry over stale targets for chat/meta prompts ('cek chat', 'baca chat',
    # 'cek chaat terbaru', 'kembali ke chat reviewer', meta/opinion questions).
    session_diff_sig = ""
    session_diff_hunks: dict[str, list[tuple[int, int]]] = {}
    session_context_active = False
    session_goal_text = ""
    session_test_files: list[str] = []
    has_lexical_explicit = bool(verified_line_anchors or verified_explicit_files or explicit_syms)
    if isinstance(session_context, Mapping):
        session_diff_sig = str(session_context.get("diff_sig") or "").strip()

    if not has_lexical_explicit and not structured_anchors and _is_chat_coordination_prompt(text):
        return HeadshotPack(
            anchors={
                "line_ranges": [],
                "files": [],
                "symbols": [],
                "keywords": [],
                "session_context": False,
            },
            source="none",
            latency_ms=_elapsed_ms(),
            skipped_reason="conversational_or_low_signal",
            session_diff_sig=session_diff_sig,
        )

    is_continuation = is_session_continuation_prompt(text) or bool(
        isinstance(session_context, Mapping) and session_context.get("mid_task_refresh")
    )
    prompt_mentions_test = bool(_PROMPT_MENTIONS_TEST_RE.search(text))

    if isinstance(session_context, Mapping):
        if not has_lexical_explicit and is_continuation:
            ctx_goal = str(session_context.get("active_goal") or session_context.get("goal") or "").strip()
            ctx_prev_anc = (
                session_context.get("prev_anchors")
                if isinstance(session_context.get("prev_anchors"), Mapping)
                else None
            )
            ctx_mod_raw = [str(f) for f in (session_context.get("modified_files") or []) if str(f or "").strip()]
            ctx_rec_raw = [str(f) for f in (session_context.get("recent_files") or []) if str(f or "").strip()]
            ctx_syms_raw = [str(s) for s in (session_context.get("active_symbols") or []) if str(s or "").strip()]
            raw_hunks = session_context.get("diff_hunks")
            if isinstance(raw_hunks, Mapping):
                for hf, hranges in raw_hunks.items():
                    abs_hp, norm_hp = _safe_contained_file(root, str(hf or ""))
                    if abs_hp is None or not isinstance(hranges, Sequence):
                        continue
                    valid_r: list[tuple[int, int]] = []
                    for item in hranges:
                        if isinstance(item, (list, tuple)) and len(item) >= 2:
                            try:
                                s0, e0 = int(item[0]), int(item[1])
                                if s0 > 0:
                                    valid_r.append((s0, max(s0, e0)))
                            except (TypeError, ValueError):
                                pass
                    if valid_r:
                        session_diff_hunks[norm_hp] = valid_r[:6]

            ctx_line_anchors: list[dict[str, Any]] = []
            ctx_test_line_anchors: list[dict[str, Any]] = []
            ctx_impl_files_ordered: list[str] = []
            ctx_test_files_ordered: list[str] = []
            ctx_syms_ordered: list[str] = []

            def _push_ctx_file(raw_p: str) -> None:
                abs_cf, norm_cf = _safe_contained_file(root, raw_p)
                if abs_cf is None:
                    return
                if _is_test_rel(norm_cf):
                    if norm_cf not in ctx_test_files_ordered:
                        ctx_test_files_ordered.append(norm_cf)
                else:
                    if norm_cf not in ctx_impl_files_ordered:
                        ctx_impl_files_ordered.append(norm_cf)

            def _push_ctx_sym(raw_s: str) -> None:
                sv = str(raw_s or "").strip()
                if not sv or _is_low_value_symbol(sv):
                    return
                parts = [p for p in sv.split(".") if p]
                if len(parts) >= 2 and any(p.startswith("_") for p in parts[1:]) and (
                    parts[0].startswith("test_") or parts[0].startswith("Test")
                ):
                    return
                if not prompt_mentions_test and parts and parts[0].startswith("test_"):
                    return
                if sv not in ctx_syms_ordered:
                    ctx_syms_ordered.append(sv)

            # Priority: modified implementation code -> goal-extracted impl -> prev_anchors impl
            # -> recent impl code -> modified non-code. Test files route to TESTS unless prompt
            # explicitly mentions tests or there are no implementation files at all.
            mod_impl_code = [f for f in ctx_mod_raw if _is_code_file_rel(f) and not _is_test_rel(f)]
            mod_test_code = [f for f in ctx_mod_raw if _is_code_file_rel(f) and _is_test_rel(f)]
            mod_non_code = [f for f in ctx_mod_raw if not _is_code_file_rel(f)]
            for mf in mod_impl_code:
                _push_ctx_file(mf)
            for mtf in mod_test_code:
                _push_ctx_file(mtf)

            if ctx_goal:
                g_lines = extract_explicit_line_anchors(ctx_goal, norm_known, root=root)
                g_files, g_syms = extract_explicit_code_anchors(ctx_goal, norm_known)
                for gla in g_lines:
                    abs_gl, norm_gl = _safe_contained_file(root, str(gla.get("path") or ""))
                    if abs_gl is not None:
                        if _is_test_rel(norm_gl) and not prompt_mentions_test:
                            ctx_test_line_anchors.append({**gla, "path": norm_gl})
                        else:
                            ctx_line_anchors.append({**gla, "path": norm_gl})
                        _push_ctx_file(norm_gl)
                for gf in g_files:
                    _push_ctx_file(gf)
                for gs in g_syms:
                    _push_ctx_sym(gs)

            if ctx_prev_anc is not None:
                for pla in (ctx_prev_anc.get("line_ranges") or []):
                    if isinstance(pla, Mapping):
                        abs_pl, norm_pl = _safe_contained_file(root, str(pla.get("path") or ""))
                        if abs_pl is not None:
                            if _is_test_rel(norm_pl) and not prompt_mentions_test:
                                ctx_test_line_anchors.append({**dict(pla), "path": norm_pl})
                            else:
                                ctx_line_anchors.append({**dict(pla), "path": norm_pl})
                            _push_ctx_file(norm_pl)
                for pf in (ctx_prev_anc.get("files") or []):
                    _push_ctx_file(str(pf or ""))
                for ps in (ctx_prev_anc.get("symbols") or []):
                    _push_ctx_sym(str(ps or ""))

            for asym in ctx_syms_raw:
                _push_ctx_sym(asym)

            for rf in ctx_rec_raw:
                if _is_code_file_rel(rf):
                    _push_ctx_file(rf)

            # Include modified non-code files (e.g. Reviewer Chat.md) only if active session has code context
            # or a non-empty goal referencing work in progress
            ctx_goal_raw_toks = _split_ident_tokens(ctx_goal) if ctx_goal else []
            ctx_goal_kws = _filter_inferred_keywords(
                [t for t in ctx_goal_raw_toks if len(t) >= 3 and t not in _IDENT_STOPWORDS and t not in _GENERIC_SYM_TOKENS]
            )[:32]
            goal_has_code_intent = bool(ctx_goal and _has_code_intent(ctx_goal, ctx_goal_kws))
            has_impl_code = any(_is_code_file_rel(f) for f in ctx_impl_files_ordered)
            has_code_files = has_impl_code or any(_is_code_file_rel(f) for f in ctx_test_files_ordered)
            if has_code_files or goal_has_code_intent:
                for mnf in mod_non_code[:2]:
                    _push_ctx_file(mnf)

            if prompt_mentions_test:
                ctx_files_final = (ctx_impl_files_ordered + ctx_test_files_ordered)[:12]
                ctx_lines_final = (ctx_line_anchors + ctx_test_line_anchors)[:16]
            elif ctx_impl_files_ordered or ctx_line_anchors or ctx_syms_ordered:
                ctx_files_final = ctx_impl_files_ordered[:12]
                ctx_lines_final = ctx_line_anchors[:16]
                session_test_files = ctx_test_files_ordered[:6]
            else:
                ctx_files_final = ctx_test_files_ordered[:12]
                ctx_lines_final = ctx_test_line_anchors[:16]

            if ctx_lines_final or has_code_files or ctx_syms_ordered or goal_has_code_intent:
                session_context_active = True
                session_goal_text = ctx_goal
                verified_line_anchors = ctx_lines_final
                verified_explicit_files = ctx_files_final
                explicit_syms = ctx_syms_ordered[:12]
                # CRITICAL: replace lexical prompt keywords ("next"/"lanjut") with goal keywords only!
                keywords = ctx_goal_kws

    anchors_struct = {
        "line_ranges": verified_line_anchors[:16],
        "files": verified_explicit_files[:16],
        "symbols": explicit_syms[:16],
        "keywords": keywords[:64],
        "session_context": session_context_active,
    }

    lines_cache: dict[str, list[str] | None] = {}
    file_sigs: dict[str, list[int]] = {}
    used_cbm = False
    used_ast = False

    targets: list[dict[str, Any]] = []
    seen_target_keys: set[tuple[str, str, int, int]] = set()
    covered_files: set[str] = set()
    covered_syms_low: set[str] = set()

    explicit_sym_low = {s.lower() for s in explicit_syms}
    explicit_sym_leaf_low = {s.split(".")[-1].lower() for s in explicit_syms}

    def _add_target(entry: dict[str, Any]) -> bool:
        if len(targets) >= target_cap:
            return False
        rel = str(entry.get("path") or "")
        qual = str(entry.get("qualname") or "")
        s_ln = int(entry.get("start_line") or 0)
        e_ln = int(entry.get("end_line") or 0)
        abs_p, norm_rel = _safe_contained_file(root, rel)
        if abs_p is None:
            return False
        if _is_nested_private_test_symbol(norm_rel, qual) and qual.lower() not in explicit_sym_low:
            return False
        # Prevent duplicate or contained overlap in same file unless explicit range
        for ex in targets:
            if ex["path"] != norm_rel:
                continue
            if qual and ex.get("qualname") == qual:
                return False
            ex_s, ex_e = int(ex.get("start_line") or 0), int(ex.get("end_line") or 0)
            if not entry.get("explicit_line_range") and ex_s > 0 and s_ln > 0:
                if ex_s <= s_ln and e_ln <= ex_e:
                    return False
        key = (norm_rel, qual, s_ln, e_ln)
        if key in seen_target_keys:
            return False
        seen_target_keys.add(key)
        sig = _file_sig(abs_p)
        if sig is not None:
            file_sigs[norm_rel] = sig
        entry["path"] = norm_rel
        entry["confidence"] = "EXTRACTED"
        targets.append(entry)
        covered_files.add(norm_rel)
        if qual:
            covered_syms_low.add(qual.lower())
            covered_syms_low.add(qual.split(".")[-1].lower())
        return True

    # 2A. Priority 1: Explicit file:start[-end] anchors (disk-verified!)
    for la in verified_line_anchors:
        if len(targets) >= target_cap or _past_deadline():
            break
        rel = la["path"]
        abs_p, norm_rel = _safe_contained_file(root, rel)
        if abs_p is None:
            continue
        lines = _read_lines_cached(abs_p, norm_rel, lines_cache)
        if not lines:
            continue
        total = len(lines)
        s_ln = int(la["start_line"])
        e_ln = int(la["end_line"])
        if s_ln < 1 or s_ln > total:
            # Explicit line beyond EOF -> do not emit stale/invalid coordinate
            continue
        e_ln = min(max(s_ln, e_ln), total)
        enc_qual, enc_s, enc_e, enc_kind = _enclosing_symbol_for_line(abs_p, s_ln, rel_path=norm_rel)
        used_ast = True
        if la.get("explicit_range"):
            final_s, final_e = s_ln, e_ln
        elif enc_qual and enc_s > 0 and (enc_e - enc_s) <= 120:
            final_s, final_e = enc_s, min(enc_e, total)
        else:
            final_s = max(1, s_ln - 5)
            final_e = min(total, s_ln + 25)
        _add_target(
            {
                "path": norm_rel,
                "qualname": enc_qual,
                "start_line": final_s,
                "end_line": final_e,
                "kind": enc_kind or "range",
                "score": 100,
                "confidence": "EXTRACTED",
                "reason": "explicit_line_range",
                "explicit_line_range": True,
            }
        )

    # 2A-bis. Session diff hunks: pinpoint exact edited symbols in modified workspace files!
    if session_context_active and session_diff_hunks and len(targets) < target_cap and not _past_deadline():
        for rel_f in verified_explicit_files:
            if len(targets) >= target_cap or _past_deadline():
                break
            hranges = session_diff_hunks.get(rel_f)
            if not hranges:
                continue
            abs_p, norm_rel = _safe_contained_file(root, rel_f)
            if abs_p is None:
                continue
            lines = _read_lines_cached(abs_p, norm_rel, lines_cache)
            if not lines:
                continue
            total = len(lines)
            sym_hunk_entries: list[dict[str, Any]] = []
            raw_hunk_fallback: tuple[int, int] | None = None
            goal_kw_set = set(_filter_inferred_keywords(keywords))
            for s_ln, e_ln in hranges:
                if s_ln < 1 or s_ln > total:
                    continue
                enc_qual, enc_s, enc_e, enc_kind = _enclosing_symbol_for_line(abs_p, s_ln, rel_path=norm_rel)
                used_ast = True
                if (
                    enc_qual
                    and not _is_low_value_symbol(enc_qual)
                    and not _is_nested_private_test_symbol(norm_rel, enc_qual)
                    and enc_s > 0
                ):
                    stoks = set(_split_ident_tokens(enc_qual))
                    kw_boost = sum(3 for k in goal_kw_set if k in stoks)
                    kind_boost = 2 if str(enc_kind or "").lower() in {"function", "method", "async_function"} else 0
                    sym_hunk_entries.append(
                        {
                            "path": norm_rel,
                            "qualname": enc_qual,
                            "start_line": enc_s,
                            "end_line": min(enc_e, total),
                            "kind": enc_kind or "function",
                            "score": 90 + kw_boost + kind_boost,
                            "confidence": "EXTRACTED",
                            "reason": "session_diff_hunk",
                            "explicit_line_range": False,
                        }
                    )
                elif raw_hunk_fallback is None:
                    raw_hunk_fallback = (s_ln, e_ln)

            sym_hunk_entries.sort(key=lambda e: (-int(e["score"]), int(e["start_line"])))
            added_for_file = 0
            for ent in sym_hunk_entries:
                if added_for_file >= 2 or len(targets) >= target_cap:
                    break
                if _add_target(ent):
                    added_for_file += 1
            if added_for_file == 0 and raw_hunk_fallback is not None and len(targets) < target_cap:
                s0, e0 = raw_hunk_fallback
                _add_target(
                    {
                        "path": norm_rel,
                        "qualname": "",
                        "start_line": max(1, s0 - 3),
                        "end_line": min(total, max(e0, s0 + 15)),
                        "kind": "range",
                        "score": 76,
                        "confidence": "EXTRACTED",
                        "reason": "session_diff_hunk",
                        "explicit_line_range": False,
                    }
                )

    # 2B. Priority 2: CBM verified symbols (include_tests=True so explicit test files resolve!)
    inferred_keywords = _filter_inferred_keywords(keywords)
    explicit_file_cbm_counts: dict[str, int] = {}
    if (verified_explicit_files or explicit_syms) and len(targets) < target_cap and not _past_deadline():
        cbm_hits = cbm_bridge.query_cbm_symbols(
            root,
            files=verified_explicit_files[:12],
            symbols=explicit_syms[:12],
            terms=inferred_keywords[:8] if verified_explicit_files else (),
            limit=max(16, target_cap * 3),
            include_tests=True,
            verify_disk=True,
        )
        if cbm_hits:
            used_cbm = True
        explicit_file_set = set(verified_explicit_files)
        # Process explicitly named symbols first so they can never be crowded out by file-only hits
        exact_cbm_hits: list[dict[str, Any]] = []
        file_cbm_hits: list[dict[str, Any]] = []
        for hit in cbm_hits:
            hp = str(hit.get("path") or "")
            hq = str(hit.get("qualname") or "")
            hleaf = hq.split(".")[-1].lower() if hq else str(hit.get("name") or "").lower()
            is_exact_sym = hq.lower() in explicit_sym_low or hleaf in explicit_sym_leaf_low
            if is_exact_sym:
                exact_cbm_hits.append(hit)
            elif hp in explicit_file_set:
                file_cbm_hits.append(hit)

        for hit in exact_cbm_hits:
            if len(targets) >= target_cap:
                break
            hp = str(hit.get("path") or "")
            hq = str(hit.get("qualname") or "")
            if hit.get("via") == "ast_reverified":
                used_ast = True
            _add_target(
                {
                    "path": hp,
                    "qualname": hq,
                    "start_line": int(hit.get("start_line") or 0),
                    "end_line": int(hit.get("end_line") or 0),
                    "kind": str(hit.get("label") or "symbol").lower(),
                    "score": int(hit.get("score") or 20) + 50,
                    "confidence": "EXTRACTED",
                    "reason": "explicit_symbol_cbm",
                    "explicit_line_range": False,
                }
            )

        for hit in file_cbm_hits:
            if len(targets) >= target_cap:
                break
            hp = str(hit.get("path") or "")
            hq = str(hit.get("qualname") or "")
            # Skip files already covered by explicit line ranges / explicit symbols, and cap to 1/file
            if hp in covered_files or explicit_file_cbm_counts.get(hp, 0) >= 1:
                continue
            if _is_low_value_symbol(hq) or _is_nested_private_test_symbol(hp, hq):
                continue
            sym_toks = set(_split_ident_tokens(hq))
            matched_kws = [kw for kw in inferred_keywords if kw in sym_toks]
            has_strong_kw = len(matched_kws) >= 2 or any(len(kw) >= 5 for kw in matched_kws)
            if not has_strong_kw:
                continue
            if hit.get("via") == "ast_reverified":
                used_ast = True
            if _add_target(
                {
                    "path": hp,
                    "qualname": hq,
                    "start_line": int(hit.get("start_line") or 0),
                    "end_line": int(hit.get("end_line") or 0),
                    "kind": str(hit.get("label") or "symbol").lower(),
                    "score": 45 + len(matched_kws) * 6,
                    "confidence": "EXTRACTED",
                    "reason": "explicit_file_cbm",
                    "explicit_line_range": False,
                }
            ):
                explicit_file_cbm_counts[hp] = explicit_file_cbm_counts.get(hp, 0) + 1

    # 2C. Priority 3: AST / symbol_reader fallback for uncovered explicit files or explicit symbols
    if len(targets) < target_cap and not _past_deadline():
        for rel in verified_explicit_files:
            if len(targets) >= target_cap or _past_deadline():
                break
            abs_p, norm_rel = _safe_contained_file(root, rel)
            if abs_p is None:
                continue
            lines = _read_lines_cached(abs_p, norm_rel, lines_cache)
            if not lines:
                continue
            total = len(lines)
            matched_in_file = False
            try:
                idx = get_or_build_index(abs_p)
            except Exception:
                idx = None
            if idx is not None and idx.symbols:
                used_ast = True
                # First match any explicit symbols in this file
                for sym in idx.symbols:
                    if len(targets) >= target_cap:
                        break
                    qlow = sym.qualname.lower()
                    nlow = sym.name.lower()
                    if qlow in explicit_sym_low or nlow in explicit_sym_leaf_low:
                        if _add_target(
                            {
                                "path": norm_rel,
                                "qualname": sym.qualname,
                                "start_line": int(sym.start_line),
                                "end_line": min(int(sym.end_line), total),
                                "kind": str(sym.kind),
                                "score": 75,
                                "confidence": "EXTRACTED",
                                "reason": "explicit_symbol_ast",
                                "explicit_line_range": False,
                            }
                        ):
                            matched_in_file = True
                # If file was explicitly named and still has no target at all, pick best strongly-matched symbol
                if norm_rel not in covered_files and not matched_in_file:
                    best_sym = None
                    best_sc = 0
                    for sym in idx.symbols:
                        if _is_low_value_symbol(sym.qualname) or _is_nested_private_test_symbol(norm_rel, sym.qualname):
                            continue
                        sym_toks = set(_split_ident_tokens(sym.qualname))
                        matched_kws = [kw for kw in inferred_keywords if kw in sym_toks]
                        if not (len(matched_kws) >= 2 or any(len(kw) >= 5 for kw in matched_kws)):
                            continue
                        sc = sum(6 if len(kw) >= 5 else 4 for kw in matched_kws)
                        if sc > best_sc:
                            best_sc = sc
                            best_sym = sym
                    if best_sym is not None and best_sc > 0:
                        _add_target(
                            {
                                "path": norm_rel,
                                "qualname": best_sym.qualname,
                                "start_line": int(best_sym.start_line),
                                "end_line": min(int(best_sym.end_line), total),
                                "kind": str(best_sym.kind),
                                "score": 45 + best_sc,
                                "confidence": "EXTRACTED",
                                "reason": "explicit_file_ast",
                                "explicit_line_range": False,
                            }
                        )
            if norm_rel not in covered_files:
                used_ast = True
                _add_target(
                    {
                        "path": norm_rel,
                        "qualname": "",
                        "start_line": 1,
                        "end_line": min(total, 80),
                        "kind": "file",
                        "score": 25,
                        "confidence": "EXTRACTED",
                        "reason": "explicit_file",
                        "explicit_line_range": False,
                    }
                )

    # Uncovered explicit symbols without explicit file (AST fallback when CBM absent)
    uncovered_syms = [
        s for s in explicit_syms
        if s.lower() not in covered_syms_low and s.split(".")[-1].lower() not in covered_syms_low
    ]
    if uncovered_syms and norm_known and len(targets) < target_cap and not _past_deadline():
        cand_def_files = _find_files_defining_symbols(
            root,
            norm_known,
            uncovered_syms[:6],
            already=covered_files,
            limit=4,
        )
        for rel in cand_def_files:
            if len(targets) >= target_cap or _past_deadline():
                break
            abs_p, norm_rel = _safe_contained_file(root, rel)
            if abs_p is None:
                continue
            lines = _read_lines_cached(abs_p, norm_rel, lines_cache)
            if not lines:
                continue
            try:
                idx = get_or_build_index(abs_p)
            except Exception:
                continue
            for sym_name in uncovered_syms[:6]:
                hit, _ = resolve_symbol(idx, sym_name)
                if hit is not None and 1 <= hit.start_line <= len(lines):
                    used_ast = True
                    _add_target(
                        {
                            "path": norm_rel,
                            "qualname": hit.qualname,
                            "start_line": int(hit.start_line),
                            "end_line": min(int(hit.end_line), len(lines)),
                            "kind": str(hit.kind),
                            "score": 70,
                            "confidence": "EXTRACTED",
                            "reason": "explicit_symbol_scan_ast",
                            "explicit_line_range": False,
                        }
                    )

    # Sort EXTRACTED targets deterministically by priority score:
    # explicit line ranges always first, then implementation files before test files.
    targets.sort(
        key=lambda t: (
            0 if t.get("explicit_line_range") else (1 if not _is_test_rel(str(t.get("path") or "")) else 2),
            -int(t.get("score") or 0),
            str(t.get("path") or ""),
            int(t.get("start_line") or 0),
        )
    )
    targets = targets[:target_cap]

    # 3. CANDIDATES [INFERRED] — ONLY when there are NO EXTRACTED targets!
    candidates: list[dict[str, Any]] = []
    has_intent = False
    inferred_telemetry: dict[str, Any] = {}
    if not targets and max_inferred > 0 and not _past_deadline():
        if not inferred_keywords:
            return HeadshotPack(
                anchors=anchors_struct,
                source="none",
                latency_ms=_elapsed_ms(),
                skipped_reason="conversational_or_low_signal",
                session_diff_sig=session_diff_sig,
            )
        intent_text = session_goal_text if session_context_active and session_goal_text else text
        has_intent = _has_code_intent(intent_text, inferred_keywords)
        req_terms = 1 if has_intent else 2
        cbm_cands = cbm_bridge.query_cbm_inferred_candidates(
            root,
            inferred_keywords,
            limit=max_inferred,
            min_matched_terms=req_terms,
            prompt_text=intent_text,
            telemetry_out=inferred_telemetry,
        )
        cbm_abstained = bool(inferred_telemetry.get("abstained")) and str(
            inferred_telemetry.get("mode") or ""
        ) in ("abstained", "hybrid_fts_vec_graph", "hybrid_fts_graph")
        if cbm_cands:
            used_cbm = True
            for c in cbm_cands:
                abs_p, norm_rel = _safe_contained_file(root, str(c.get("path") or ""))
                if abs_p is None:
                    continue
                sig = _file_sig(abs_p)
                if sig is not None:
                    file_sigs[norm_rel] = sig
                candidates.append({**c, "path": norm_rel, "confidence": "INFERRED"})
        elif norm_known and not cbm_abstained:
            # Bounded AST fallback for vague prompt when CBM is absent or legacy-empty
            scored_files: list[tuple[int, str]] = []
            for rel in norm_known[:400]:
                if _is_test_rel(rel):
                    continue
                stem_toks = set(_split_ident_tokens(Path(rel).stem))
                matched = [kw for kw in inferred_keywords if kw in stem_toks]
                if not (
                    len(matched) >= max(2, req_terms)
                    or (req_terms <= 1 and any(len(kw) >= 5 for kw in matched))
                ):
                    continue
                sc = sum(6 for _ in matched)
                scored_files.append((sc, rel))
            scored_files.sort(key=lambda pair: (-pair[0], len(pair[1]), pair[1]))
            for sc, rel in scored_files[: max_inferred]:
                abs_p, norm_rel = _safe_contained_file(root, rel)
                if abs_p is None:
                    continue
                try:
                    idx = get_or_build_index(abs_p)
                except Exception:
                    continue
                best_s = None
                best_s_sc = -1
                for sym in idx.symbols:
                    if _is_low_value_symbol(sym.qualname):
                        continue
                    stoks = set(_split_ident_tokens(sym.qualname))
                    ssc = sum(4 for kw in inferred_keywords if kw in stoks)
                    if ssc > best_s_sc:
                        best_s_sc = ssc
                        best_s = sym
                if best_s is not None and (best_s_sc > 0 or sc >= 6):
                    used_ast = True
                    sig = _file_sig(abs_p)
                    if sig is not None:
                        file_sigs[norm_rel] = sig
                    candidates.append(
                        {
                            "path": norm_rel,
                            "qualname": best_s.qualname,
                            "start_line": int(best_s.start_line),
                            "end_line": int(best_s.end_line),
                            "score": sc + max(0, best_s_sc),
                            "confidence": "INFERRED",
                            "via": "ast_token_inferred",
                        }
                    )

        # Tier-2 Gemini 3.5 Flash Lite semantic fallback (ONLY when no explicit/session/diff targets
        # AND Tier-1 abstained or had low-margin conceptual uncertainty).
        if headshot_tier2_enabled(explicit=enable_tier2, has_custom_caller=tier2_caller is not None):
            t2_trigger = _should_trigger_tier2(
                intent_text=intent_text,
                has_intent=has_intent,
                session_context_active=session_context_active,
                cbm_abstained=cbm_abstained,
                candidates=candidates,
                inferred_telemetry=inferred_telemetry,
            )
            if t2_trigger:
                t2_cands = _resolve_tier2_flash_lite(
                    root,
                    intent_text,
                    norm_known=norm_known,
                    max_inferred=max_inferred,
                    inferred_telemetry=inferred_telemetry,
                    trigger_reason=t2_trigger,
                    mitm_dir=mitm_dir,
                    timeout_sec=tier2_timeout_sec,
                    model=tier2_model,
                    tier2_caller=tier2_caller,
                    cache_data_dir=tier2_cache_dir,
                )
                if t2_cands:
                    candidates = []
                    for tc in t2_cands:
                        abs_p, norm_rel = _safe_contained_file(root, str(tc.get("path") or ""))
                        if abs_p is None:
                            continue
                        sig = _file_sig(abs_p)
                        if sig is not None:
                            file_sigs[norm_rel] = sig
                        if str(tc.get("via") or "").startswith("cbm"):
                            used_cbm = True
                        else:
                            used_ast = True
                        candidates.append({**tc, "path": norm_rel, "confidence": "INFERRED"})
                    if candidates:
                        inferred_telemetry["mode"] = "tier2_flash_lite"
                        inferred_telemetry["abstained"] = False
                        inferred_telemetry["abstain_reason"] = ""

    if not targets and not candidates:
        skip_reason = "conversational_or_low_signal" if not has_intent else "no_verified_targets"
        if has_intent and inferred_telemetry.get("abstained"):
            ab_rsn = str(inferred_telemetry.get("abstain_reason") or "").strip()
            skip_reason = f"inferred_abstained:{ab_rsn}" if ab_rsn else "inferred_abstained"
        return HeadshotPack(
            anchors=anchors_struct,
            source="none",
            latency_ms=_elapsed_ms(),
            skipped_reason=skip_reason,
            session_diff_sig=session_diff_sig,
            inferred_telemetry=inferred_telemetry,
        )

    # 4. TESTS & VERIFY (strictly verified files, bounded — NEVER unbounded os.walk!)
    tests: list[dict[str, Any]] = []
    seen_test_paths: set[str] = set()

    def _add_test(path: str, qualname: str = "", start_line: int = 0, end_line: int = 0) -> None:
        if len(tests) >= max_tests:
            return
        abs_p, norm_rel = _safe_contained_file(root, path)
        if abs_p is None or norm_rel in seen_test_paths:
            return
        seen_test_paths.add(norm_rel)
        tests.append(
            {
                "path": norm_rel,
                "qualname": qualname,
                "start_line": int(start_line),
                "end_line": int(end_line),
                "confidence": "EXTRACTED",
            }
        )

    # Explicit test files and session-carried test files first
    for ef in verified_explicit_files:
        if _is_test_rel(ef):
            _add_test(ef)
    for stf in session_test_files:
        if _is_test_rel(stf):
            _add_test(stf)

    if targets and len(tests) < max_tests and not _past_deadline():
        cbm_tests = cbm_bridge.query_cbm_tests_for_targets(
            root, targets, keywords=keywords, limit=max_tests
        )
        if cbm_tests:
            used_cbm = True
        for ct in cbm_tests:
            _add_test(
                str(ct.get("path") or ""),
                str(ct.get("qualname") or ""),
                int(ct.get("start_line") or 0),
                int(ct.get("end_line") or 0),
            )

    if targets and len(tests) < max_tests and not _past_deadline():
        target_files = [t["path"] for t in targets]
        # Direct tests/test_<stem>.py probe first
        for tf in target_files:
            st = Path(tf).stem.lower()
            for cand in (f"tests/test_{st}.py", f"tests/{st}_test.py"):
                if (root / cand).is_file():
                    _add_test(cand)
        # Bounded dev_tools._find_related_tests (ALWAYS pass source_files to avoid os.walk!)
        if len(tests) < max_tests:
            bounded_test_files = [
                root / rel for rel in norm_known if _is_test_rel(rel) and (root / rel).is_file()
            ][:120]
            if bounded_test_files:
                for rel_t in _find_related_tests(
                    root,
                    target_files,
                    set(),
                    source_files=bounded_test_files,
                ):
                    _add_test(rel_t)

    verify_cmd = _format_verify_cmd([t["path"] for t in tests])

    # 5. Graphify DNA 1-hop advisory (explicit EXTRACTED targets only; never enters READ_NEXT)
    graph_advisory: dict[str, Any] = {}
    if targets and not _past_deadline():
        graph_advisory = cbm_bridge.query_cbm_graph_advisory(
            root, targets, max_edges=4, max_neighbors=8, max_chars=300
        )
        if graph_advisory.get("rendered"):
            used_cbm = True

    # 6. MEMORY invariants (1-2 relevant bullets)
    invariants: list[str] = []
    if targets:
        target_stems = {Path(t["path"]).stem.lower() for t in targets}
        target_sym_names = [str(t.get("qualname") or "").split(".")[-1] for t in targets if t.get("qualname")]
        invariants = score_memory_invariants(
            target_stems,
            target_sym_names,
            keywords,
            memory_facts=memory_facts,
            memory_constraints=memory_constraints,
            root=root,
            max_invariants=2,
        )

    # 7. READ_NEXT (ONLY from verified EXTRACTED targets) + optional opt-in excerpts
    read_next_requests = _build_read_next_requests(targets, limit=6) if targets else []
    excerpts = (
        _build_optin_excerpts(root, targets, lines_cache)
        if (want_excerpts and targets and not _past_deadline())
        else []
    )

    if used_cbm and used_ast:
        source = "mixed"
    elif used_cbm:
        source = "cbm"
    elif used_ast:
        source = "ast"
    else:
        source = "none"

    rendered, truncated = _render_pack(
        sid=sid,
        source=source,
        targets=targets,
        candidates=candidates,
        tests=tests,
        verify_cmd=verify_cmd,
        read_next_requests=read_next_requests,
        graph_advisory=graph_advisory,
        invariants=invariants,
        excerpts=excerpts,
        max_bytes=budget_bytes,
    )
    pack_hash = _compute_pack_hash(targets, candidates, tests, verify_cmd)

    return HeadshotPack(
        targets=targets,
        candidates=candidates,
        tests=tests,
        verify_cmd=verify_cmd,
        read_next_requests=read_next_requests,
        graph_advisory=graph_advisory,
        anchors=anchors_struct,
        invariants=invariants,
        file_sigs=file_sigs,
        rendered=rendered,
        pack_hash=pack_hash,
        source=source,
        latency_ms=_elapsed_ms(),
        truncated=truncated,
        graph_expanded=bool(graph_advisory.get("rendered")),
        skipped_reason="",
        session_diff_sig=session_diff_sig,
        inferred_telemetry=inferred_telemetry,
    )


# ---------------------------------------------------------------------------
# Trusted Hook <-> MITM dedupe record (cannot be spoofed from <USER_REQUEST>)
# ---------------------------------------------------------------------------


def normalize_prompt_hash(prompt: str) -> str:
    norm = " ".join(str(prompt or "").split()).strip()
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]


def _dedupe_paths(data_dir: Path | str | None = None) -> tuple[Path, Path]:
    ddir = cbm_index.resolve_cbm_index_data_dir(data_dir)
    return ddir / "headshot_dedupe.json", ddir / ".headshot_dedupe.lock"


def record_headshot_dedupe(
    workspace: Path | str,
    prompt: str,
    pack_hash: str,
    *,
    data_dir: Path | str | None = None,
) -> None:
    """Persist a trusted record so MITM skips duplicate injection for this prompt."""
    ph = normalize_prompt_hash(prompt)
    ws = cbm_bridge._norm_path_key(workspace)
    if not ph or not ws or not pack_hash:
        return
    try:
        rec_path, lock_path = _dedupe_paths(data_dir)
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        with file_flock(lock_path, timeout_sec=1.0):
            entries: dict[str, Any] = {}
            if rec_path.is_file():
                try:
                    raw = json.loads(rec_path.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(raw, dict):
                        entries = raw
                except Exception:
                    entries = {}
            # Prune expired entries
            entries = {
                k: v for k, v in entries.items()
                if isinstance(v, dict) and (now - float(v.get("ts") or 0.0)) < _DEDUPE_TTL_S
            }
            key = f"{ws}::{ph}"
            entries[key] = {
                "workspace": ws,
                "prompt_hash": ph,
                "pack_hash": str(pack_hash),
                "ts": now,
            }
            tmp = rec_path.parent / f".headshot_dedupe.{os.getpid()}.{time.time_ns()}.tmp"
            try:
                tmp.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, rec_path)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
    except Exception:
        pass


def has_recent_headshot_dedupe(
    workspace: Path | str | None,
    prompt: str,
    *,
    data_dir: Path | str | None = None,
    ttl_s: float = _DEDUPE_TTL_S,
) -> bool:
    """Check whether PreInvocation recently injected a trusted Head-Shot pack for this prompt."""
    ph = normalize_prompt_hash(prompt)
    if not ph:
        return False
    ws = cbm_bridge._norm_path_key(workspace) if workspace else ""
    try:
        rec_path, _ = _dedupe_paths(data_dir)
        if not rec_path.is_file():
            return False
        raw = json.loads(rec_path.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(raw, dict):
            return False
        now = time.time()
        if ws:
            entry = raw.get(f"{ws}::{ph}")
            if isinstance(entry, dict) and (now - float(entry.get("ts") or 0.0)) <= ttl_s:
                return True
        else:
            for entry in raw.values():
                if (
                    isinstance(entry, dict)
                    and entry.get("prompt_hash") == ph
                    and (now - float(entry.get("ts") or 0.0)) <= ttl_s
                ):
                    return True
    except Exception:
        return False
    return False


# ---------------------------------------------------------------------------
# Dedicated Head-Shot Event Log & KPI Inspector (read-only UI telemetry)
# ---------------------------------------------------------------------------

_EVENTS_MAX_COUNT = 500
_EVENTS_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
_EVENT_PROMPT_PREVIEW_MAX = 280
_EVENT_RENDERED_MAX_BYTES = 3276  # 3.2 KB
_EVENTS_LOCK_TIMEOUT_S = 1.0

_EXTRA_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
)
_EXTRA_AUTH_HEADER_RE = re.compile(
    r"(Authorization\s*:\s*(?:Basic|Token|ApiKey|Digest|AWS4-HMAC-SHA256)\s+)[^\s,;\"']+",
    re.IGNORECASE,
)
_EXTRA_QUERY_TOKEN_RE = re.compile(
    r"([?&](?:api_?key|access_?token|auth_?token|token|auth|key|secret|password|passwd|sig|signature)=)[^&\s\"'<>#]+",
    re.IGNORECASE,
)
_EXTRA_BARE_KEY_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|glpat-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16})\b"
)

_CANONICAL_OUTCOMES: tuple[str, ...] = (
    "injected_extracted",
    "injected_inferred_t1",
    "injected_inferred_t2",
    "reused",
    "abstained",
    "skipped",
    "error",
)


def resolve_headshot_events_paths(data_dir: Path | str | None = None) -> tuple[Path, Path]:
    ddir = cbm_index.resolve_cbm_index_data_dir(data_dir)
    return ddir / "headshot_events.jsonl", ddir / ".headshot_events.lock"


def sanitize_headshot_log_text(
    text: str,
    *,
    max_chars: int = 0,
    max_bytes: int = 0,
) -> tuple[str, bool]:
    """Scrub secrets/JWT/Authorization/query tokens and enforce char/byte caps."""
    raw = str(text or "")
    if not raw:
        return "", False
    cleaned, _ = smart_router.scrub_secrets(raw)
    cleaned = _EXTRA_JWT_RE.sub("[REDACTED:jwt]", cleaned)
    cleaned = _EXTRA_AUTH_HEADER_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _EXTRA_QUERY_TOKEN_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _EXTRA_BARE_KEY_RE.sub("[REDACTED:api_key]", cleaned)
    truncated = False
    if max_chars > 0 and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()
        truncated = True
    if max_bytes > 0:
        encoded = cleaned.encode("utf-8", errors="replace")
        if len(encoded) > max_bytes:
            cleaned = encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip()
            truncated = True
    return cleaned, truncated


def sanitize_headshot_workspace(workspace: Path | str | None) -> tuple[str, str]:
    """Return ``(repo_basename, sanitized_display_path)`` avoiding user home disclosure."""
    raw = str(workspace or "").strip()
    if not raw:
        return "", ""
    norm = raw.replace("\\", "/").rstrip("/")
    name = norm.rsplit("/", 1)[-1] if "/" in norm else norm
    display = norm
    try:
        home_norm = str(Path.home()).replace("\\", "/").rstrip("/")
        if home_norm and norm.lower().startswith(home_norm.lower() + "/"):
            display = "~" + norm[len(home_norm):]
        elif home_norm and norm.lower() == home_norm.lower():
            display = "~"
    except Exception:
        pass
    # Fallback redaction of /Users/<name>/ or C:/Users/<name>/ if different from current home
    display = re.sub(r"(?i)^([a-z]:)?/(?:Users|home)/[^/]+/", "~/", display)
    return name, display


def _compact_coord_entries(items: Any, *, limit: int) -> list[dict[str, Any]]:
    """Keep strictly safe coordinate metadata — never raw code excerpts or tool output."""
    out: list[dict[str, Any]] = []
    if not isinstance(items, (list, tuple)):
        return out
    for it in items:
        if not isinstance(it, Mapping):
            continue
        path = str(it.get("path") or "").replace("\\", "/").strip()
        if not path:
            continue
        entry: dict[str, Any] = {"path": path}
        qual = str(it.get("qualname") or "").strip()
        if qual:
            entry["qualname"] = qual[:160]
        try:
            sl = int(it.get("start_line") or 0)
            el = int(it.get("end_line") or 0)
            if sl > 0:
                entry["start_line"] = sl
                entry["end_line"] = el if el >= sl else sl
        except (TypeError, ValueError):
            pass
        conf = str(it.get("confidence") or "").strip()
        if conf:
            entry["confidence"] = conf[:32]
        out.append(entry)
        if len(out) >= limit:
            break
    return out


def _compact_test_entries(items: Any, *, limit: int = 8) -> list[str]:
    out: list[str] = []
    if not isinstance(items, (list, tuple)):
        return out
    for it in items:
        if isinstance(it, Mapping):
            p = str(it.get("path") or "").replace("\\", "/").strip()
            q = str(it.get("qualname") or "").strip()
            val = f"{p}::{q}" if (p and q) else p
        else:
            val = str(it or "").replace("\\", "/").strip()
        if val and val not in out:
            out.append(val[:200])
            if len(out) >= limit:
                break
    return out


def classify_headshot_outcome(
    *,
    injected: bool,
    reused: bool,
    target_count: int,
    candidate_count: int,
    test_count: int,
    skipped_reason: str = "",
    abstained: bool = False,
    inferred_mode: str = "",
    source: str = "",
    tier2_status: str = "",
    tier2_accepted: int = 0,
) -> str:
    """Map Head-Shot execution state into one of the 7 canonical outcomes."""
    skip_l = str(skipped_reason or "").strip().lower()
    if skip_l.startswith("error:") or skip_l == "error":
        return "error"
    if injected:
        if reused:
            return "reused"
        if target_count > 0:
            return "injected_extracted"
        t2_st = str(tier2_status or "").strip().lower()
        inf_m = str(inferred_mode or "").strip().lower()
        src_l = str(source or "").strip().lower()
        if (
            tier2_accepted > 0
            or t2_st in ("ok", "cache_hit")
            or "tier2" in inf_m
            or "tier2" in src_l
        ):
            return "injected_inferred_t2"
        if candidate_count > 0 or test_count > 0:
            return "injected_inferred_t1"
        return "injected_extracted"
    if abstained or skip_l.startswith("abstain") or skip_l.startswith("inferred_abstain"):
        return "abstained"
    return "skipped"


def _build_headshot_event_record(
    *,
    prompt: str = "",
    workspace: Path | str | None = None,
    sid: str = "",
    invocation_num: int | None = None,
    event_type: str = "pre_invocation",
    injected: bool = False,
    reused: bool = False,
    pack_hash: str = "",
    source: str = "none",
    latency_ms: float = 0.0,
    pack_bytes: int = 0,
    targets: Any = None,
    candidates: Any = None,
    tests: Any = None,
    target_count: int | None = None,
    candidate_count: int | None = None,
    test_count: int | None = None,
    graph_expanded: bool = False,
    inferred_mode: str = "",
    margin: float | None = None,
    unknown_ratio: float | None = None,
    abstained: bool = False,
    abstain_reason: str = "",
    skipped_reason: str = "",
    note: str = "",
    tier2: Mapping[str, Any] | None = None,
    rendered: str = "",
    ts: str = "",
) -> dict[str, Any]:
    t_list = _compact_coord_entries(targets, limit=12)
    c_list = _compact_coord_entries(candidates, limit=8)
    tst_list = _compact_test_entries(tests, limit=8)

    t_cnt = len(t_list) if target_count is None else max(len(t_list), int(target_count or 0))
    c_cnt = len(c_list) if candidate_count is None else max(len(c_list), int(candidate_count or 0))
    tst_cnt = len(tst_list) if test_count is None else max(len(tst_list), int(test_count or 0))

    t2_raw = tier2 if isinstance(tier2, Mapping) else {}
    t2_status = str(t2_raw.get("status") or "").strip()
    t2_accepted = int(t2_raw.get("accepted") or 0)
    t2_rejected = int(t2_raw.get("rejected") or 0)
    try:
        t2_ms = round(float(t2_raw.get("ms") or 0.0), 2)
    except (TypeError, ValueError):
        t2_ms = 0.0
    t2_attempted = bool(t2_raw.get("attempted") or t2_status or t2_accepted or t2_rejected or t2_ms > 0)
    t2_cache_hit = bool(t2_raw.get("cache_hit") or t2_status.lower() == "cache_hit")

    outcome = classify_headshot_outcome(
        injected=bool(injected),
        reused=bool(reused),
        target_count=t_cnt,
        candidate_count=c_cnt,
        test_count=tst_cnt,
        skipped_reason=skipped_reason,
        abstained=bool(abstained),
        inferred_mode=inferred_mode,
        source=source,
        tier2_status=t2_status,
        tier2_accepted=t2_accepted,
    )

    prompt_clean, _ = sanitize_headshot_log_text(
        " ".join(str(prompt or "").split()),
        max_chars=_EVENT_PROMPT_PREVIEW_MAX,
    )
    ws_name, ws_disp = sanitize_headshot_workspace(workspace)

    # Store rendered pack ONLY for injected/reused outcomes (<=3.2 KB, redacted)
    rendered_clean = ""
    rendered_truncated = False
    if outcome in ("injected_extracted", "injected_inferred_t1", "injected_inferred_t2", "reused") and rendered:
        rendered_clean, rendered_truncated = sanitize_headshot_log_text(
            rendered,
            max_bytes=_EVENT_RENDERED_MAX_BYTES,
        )

    eff_abstain_reason = str(abstain_reason or "").strip()
    eff_skipped_reason = str(skipped_reason or "").strip()
    if outcome == "abstained" and not eff_abstain_reason:
        eff_abstain_reason = eff_skipped_reason or "low_confidence_abstain"

    eff_note, _ = sanitize_headshot_log_text(note, max_chars=240)
    try:
        lat_val = round(float(latency_ms or 0.0), 2)
    except (TypeError, ValueError):
        lat_val = 0.0

    rec: dict[str, Any] = {
        "ts": str(ts or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
        "sid": str(sid or "")[:80],
        "invocation_num": int(invocation_num) if isinstance(invocation_num, int) else None,
        "event_type": str(event_type or "pre_invocation")[:40],
        "workspace": ws_name[:80],
        "workspace_path": ws_disp[:240],
        "prompt_preview": prompt_clean,
        "outcome": outcome,
        "source": str(source or "none")[:40],
        "reused": bool(reused),
        "pack_hash": str(pack_hash or "")[:32],
        "latency_ms": lat_val,
        "pack_bytes": int(pack_bytes or (len(rendered.encode("utf-8", errors="replace")) if rendered else 0)),
        "target_count": t_cnt,
        "candidate_count": c_cnt,
        "test_count": tst_cnt,
        "targets": t_list,
        "candidates": c_list,
        "tests": tst_list,
        "graph_expanded": bool(graph_expanded),
        "inferred_mode": str(inferred_mode or "")[:40],
        "margin": round(float(margin), 4) if isinstance(margin, (int, float)) else None,
        "unknown_ratio": round(float(unknown_ratio), 4) if isinstance(unknown_ratio, (int, float)) else None,
        "abstained": bool(abstained or outcome == "abstained"),
        "abstain_reason": eff_abstain_reason[:120],
        "skipped_reason": eff_skipped_reason[:120],
        "note": eff_note,
        "tier2": {
            "attempted": t2_attempted,
            "trigger": str(t2_raw.get("trigger") or "")[:64],
            "status": t2_status[:48],
            "model": str(t2_raw.get("model") or "")[:80],
            "ms": t2_ms,
            "accepted": t2_accepted,
            "rejected": t2_rejected,
            "cache_hit": t2_cache_hit,
        },
        "rendered": rendered_clean,
        "rendered_truncated": bool(rendered_truncated),
        "legacy": False,
    }
    return rec


def append_headshot_event(
    *,
    prompt: str = "",
    workspace: Path | str | None = None,
    sid: str = "",
    invocation_num: int | None = None,
    event_type: str = "pre_invocation",
    injected: bool = False,
    reused: bool = False,
    pack_hash: str = "",
    source: str = "none",
    latency_ms: float = 0.0,
    pack_bytes: int = 0,
    targets: Any = None,
    candidates: Any = None,
    tests: Any = None,
    target_count: int | None = None,
    candidate_count: int | None = None,
    test_count: int | None = None,
    graph_expanded: bool = False,
    inferred_mode: str = "",
    margin: float | None = None,
    unknown_ratio: float | None = None,
    abstained: bool = False,
    abstain_reason: str = "",
    skipped_reason: str = "",
    note: str = "",
    tier2: Mapping[str, Any] | None = None,
    rendered: str = "",
    ts: str = "",
    data_dir: Path | str | None = None,
    max_events: int = _EVENTS_MAX_COUNT,
    max_bytes: int = _EVENTS_MAX_BYTES,
) -> dict[str, Any] | None:
    """Append one bounded, redacted Head-Shot event to ``<data_dir>/headshot_events.jsonl``.

    Fail-open: never raises; protected by ``file_flock(..., timeout_sec<=1.0)`` and
    rotates/trims atomically when exceeding ``max_events`` or ``max_bytes``.
    """
    try:
        rec = _build_headshot_event_record(
            prompt=prompt,
            workspace=workspace,
            sid=sid,
            invocation_num=invocation_num,
            event_type=event_type,
            injected=injected,
            reused=reused,
            pack_hash=pack_hash,
            source=source,
            latency_ms=latency_ms,
            pack_bytes=pack_bytes,
            targets=targets,
            candidates=candidates,
            tests=tests,
            target_count=target_count,
            candidate_count=candidate_count,
            test_count=test_count,
            graph_expanded=graph_expanded,
            inferred_mode=inferred_mode,
            margin=margin,
            unknown_ratio=unknown_ratio,
            abstained=abstained,
            abstain_reason=abstain_reason,
            skipped_reason=skipped_reason,
            note=note,
            tier2=tier2,
            rendered=rendered,
            ts=ts,
        )
        events_path, lock_path = resolve_headshot_events_paths(data_dir)
        events_path.parent.mkdir(parents=True, exist_ok=True)
        line_bytes = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8", errors="replace")
        eff_max_events = max(1, int(max_events or _EVENTS_MAX_COUNT))
        eff_max_bytes = max(1024, int(max_bytes or _EVENTS_MAX_BYTES))

        with file_flock(lock_path, timeout_sec=_EVENTS_LOCK_TIMEOUT_S):
            with events_path.open("ab") as fh:
                fh.write(line_bytes)

            try:
                raw_bytes = events_path.read_bytes()
            except OSError:
                return rec
            line_count = raw_bytes.count(b"\n")
            if line_count > eff_max_events or len(raw_bytes) > eff_max_bytes:
                lines = [ln for ln in raw_bytes.splitlines(keepends=True) if ln.strip()]
                if len(lines) > eff_max_events:
                    lines = lines[-eff_max_events:]
                kept_rev: list[bytes] = []
                total_b = 0
                for ln in reversed(lines):
                    if kept_rev and (total_b + len(ln)) > eff_max_bytes:
                        break
                    kept_rev.append(ln)
                    total_b += len(ln)
                kept_rev.reverse()
                trimmed = b"".join(kept_rev)
                tmp = events_path.parent / f".headshot_events.{os.getpid()}.{time.time_ns()}.tmp"
                try:
                    tmp.write_bytes(trimmed)
                    os.replace(tmp, events_path)
                finally:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
        return rec
    except Exception:
        return None


def _parse_iso_ts(ts: str) -> float:
    raw = str(ts or "").strip()
    if not raw:
        return 0.0
    try:
        # Handle YYYY-MM-DDTHH:MM:SSZ
        import calendar
        if raw.endswith("Z"):
            raw = raw[:-1]
        if "." in raw:
            raw = raw.split(".", 1)[0]
        return float(calendar.timegm(time.strptime(raw, "%Y-%m-%dT%H:%M:%S")))
    except Exception:
        return 0.0


def _convert_legacy_auto_route_record(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """Convert a legacy ``auto_route.jsonl`` row carrying Head-Shot telemetry."""
    if not isinstance(raw, Mapping):
        return None
    has_hs = any(
        k in raw
        for k in (
            "headshot_hash",
            "headshot_source",
            "headshot_skipped_reason",
            "headshot_targets",
            "headshot_candidates",
            "headshot_ms",
            "headshot_inferred_abstained",
            "headshot_tier2_status",
        )
    )
    if not has_hs:
        return None

    pack_hash = str(raw.get("headshot_hash") or "").strip()
    t_cnt = int(raw.get("headshot_targets") or 0)
    c_cnt = int(raw.get("headshot_candidates") or 0)
    tst_cnt = int(raw.get("headshot_tests") or 0)
    pack_bytes = int(raw.get("headshot_bytes") or 0)
    skipped_reason = str(raw.get("headshot_skipped_reason") or "").strip()
    reused = bool(raw.get("headshot_reused"))
    abstained = bool(raw.get("headshot_inferred_abstained"))
    inferred_mode = str(raw.get("headshot_inferred_mode") or "").strip()
    source = str(raw.get("headshot_source") or "none").strip()
    t2_status = str(raw.get("headshot_tier2_status") or "").strip()
    t2_accepted = int(raw.get("headshot_tier2_accepted") or 0)
    t2_rejected = int(raw.get("headshot_tier2_rejected") or 0)
    try:
        t2_ms = float(raw.get("headshot_tier2_ms") or 0.0)
    except (TypeError, ValueError):
        t2_ms = 0.0
    injected = bool((pack_bytes > 0 or pack_hash) and not skipped_reason)

    inv_raw = raw.get("invocation_num")
    inv_num = int(inv_raw) if isinstance(inv_raw, int) else None
    margin_raw = raw.get("headshot_inferred_margin")
    unk_raw = raw.get("headshot_inferred_unknown_ratio")
    margin = float(margin_raw) if isinstance(margin_raw, (int, float)) and inferred_mode else None
    unk = float(unk_raw) if isinstance(unk_raw, (int, float)) and inferred_mode else None

    rec = _build_headshot_event_record(
        prompt=str(raw.get("prompt_preview") or ""),
        workspace=str(raw.get("workspace") or ""),
        sid=str(raw.get("conversation_id") or raw.get("sid") or ""),
        invocation_num=inv_num,
        event_type="legacy_auto_route",
        injected=injected,
        reused=reused,
        pack_hash=pack_hash,
        source=source,
        latency_ms=float(raw.get("headshot_ms") or 0.0),
        pack_bytes=pack_bytes,
        target_count=t_cnt,
        candidate_count=c_cnt,
        test_count=tst_cnt,
        graph_expanded=bool(raw.get("headshot_graph_expanded")),
        inferred_mode=inferred_mode,
        margin=margin,
        unknown_ratio=unk,
        abstained=abstained,
        skipped_reason=skipped_reason,
        tier2={
            "attempted": bool(t2_status or t2_accepted or t2_rejected or t2_ms > 0),
            "status": t2_status,
            "ms": t2_ms,
            "accepted": t2_accepted,
            "rejected": t2_rejected,
            "cache_hit": t2_status.lower() == "cache_hit",
        },
        rendered="",
        ts=str(raw.get("ts") or ""),
    )
    rec["legacy"] = True
    return rec


def _read_jsonl_tail(path: Path, *, max_lines: int = 1000) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if max_lines > 0 and len(lines) > max_lines:
        lines = lines[-max_lines:]
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 2)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    val = ordered[lo] * (1.0 - frac) + ordered[hi] * frac
    return round(float(val), 2)


def _normalize_loaded_event(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Ensure every loaded event has consistent schema & scrubbed text."""
    rec = dict(raw)
    prompt_clean, _ = sanitize_headshot_log_text(
        str(rec.get("prompt_preview") or ""),
        max_chars=_EVENT_PROMPT_PREVIEW_MAX,
    )
    rec["prompt_preview"] = prompt_clean
    rendered_raw = str(rec.get("rendered") or "")
    if rendered_raw:
        ren_clean, ren_trunc = sanitize_headshot_log_text(
            rendered_raw,
            max_bytes=_EVENT_RENDERED_MAX_BYTES,
        )
        rec["rendered"] = ren_clean
        rec["rendered_truncated"] = bool(rec.get("rendered_truncated") or ren_trunc)
    else:
        rec["rendered"] = ""
        rec["rendered_truncated"] = False

    outcome = str(rec.get("outcome") or "").strip()
    if outcome not in _CANONICAL_OUTCOMES:
        outcome = classify_headshot_outcome(
            injected=bool(rec.get("pack_bytes") or rec.get("pack_hash")) and not str(rec.get("skipped_reason") or ""),
            reused=bool(rec.get("reused")),
            target_count=int(rec.get("target_count") or len(rec.get("targets") or [])),
            candidate_count=int(rec.get("candidate_count") or len(rec.get("candidates") or [])),
            test_count=int(rec.get("test_count") or len(rec.get("tests") or [])),
            skipped_reason=str(rec.get("skipped_reason") or ""),
            abstained=bool(rec.get("abstained")),
            inferred_mode=str(rec.get("inferred_mode") or ""),
            source=str(rec.get("source") or ""),
            tier2_status=str((rec.get("tier2") or {}).get("status") or ""),
            tier2_accepted=int((rec.get("tier2") or {}).get("accepted") or 0),
        )
    rec["outcome"] = outcome
    rec["targets"] = _compact_coord_entries(rec.get("targets"), limit=12)
    rec["candidates"] = _compact_coord_entries(rec.get("candidates"), limit=8)
    rec["tests"] = _compact_test_entries(rec.get("tests"), limit=8)
    rec["target_count"] = max(len(rec["targets"]), int(rec.get("target_count") or 0))
    rec["candidate_count"] = max(len(rec["candidates"]), int(rec.get("candidate_count") or 0))
    rec["test_count"] = max(len(rec["tests"]), int(rec.get("test_count") or 0))
    t2 = rec.get("tier2") if isinstance(rec.get("tier2"), Mapping) else {}
    rec["tier2"] = {
        "attempted": bool(t2.get("attempted") or t2.get("status")),
        "trigger": str(t2.get("trigger") or ""),
        "status": str(t2.get("status") or ""),
        "model": str(t2.get("model") or ""),
        "ms": round(float(t2.get("ms") or 0.0), 2),
        "accepted": int(t2.get("accepted") or 0),
        "rejected": int(t2.get("rejected") or 0),
        "cache_hit": bool(t2.get("cache_hit") or str(t2.get("status") or "").lower() == "cache_hit"),
    }
    rec["legacy"] = bool(rec.get("legacy"))
    return rec


def _merge_headshot_events_dedup(
    primary_events: list[dict[str, Any]],
    legacy_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge new events with legacy ``auto_route.jsonl`` fallback without duplicates."""
    # Build lookup index for primary (native headshot_events.jsonl) records
    primary_by_hash: list[tuple[str, str, float]] = []
    primary_by_prompt: list[tuple[str, str, int | None, float]] = []
    for ev in primary_events:
        t_s = _parse_iso_ts(ev.get("ts", ""))
        sid = str(ev.get("sid") or "")
        ph = str(ev.get("pack_hash") or "")
        pp = str(ev.get("prompt_preview") or "")[:80]
        inv = ev.get("invocation_num") if isinstance(ev.get("invocation_num"), int) else None
        if ph:
            primary_by_hash.append((sid, ph, t_s))
        primary_by_prompt.append((sid, pp, inv, t_s))

    merged: list[dict[str, Any]] = list(primary_events)
    for lev in legacy_events:
        lt = _parse_iso_ts(lev.get("ts", ""))
        lsid = str(lev.get("sid") or "")
        lph = str(lev.get("pack_hash") or "")
        lpp = str(lev.get("prompt_preview") or "")[:80]
        linv = lev.get("invocation_num") if isinstance(lev.get("invocation_num"), int) else None

        dup = False
        if lph:
            for sid, ph, pt in primary_by_hash:
                if sid == lsid and ph == lph and (pt == 0.0 or lt == 0.0 or abs(pt - lt) <= 10.0):
                    dup = True
                    break
        if not dup:
            for sid, pp, inv, pt in primary_by_prompt:
                if sid != lsid:
                    continue
                if pp and lpp and pp == lpp and (pt == 0.0 or lt == 0.0 or abs(pt - lt) <= 10.0):
                    dup = True
                    break
                if (
                    inv is not None
                    and linv is not None
                    and inv > 0
                    and inv == linv
                    and (pt == 0.0 or lt == 0.0 or abs(pt - lt) <= 10.0)
                ):
                    dup = True
                    break
        if not dup:
            merged.append(lev)

    # Sort newest first (stable on ts string / parsed epoch)
    merged.sort(key=lambda e: (_parse_iso_ts(e.get("ts", "")), str(e.get("ts") or "")), reverse=True)
    return merged


def summarize_headshot_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute deduplicated KPI metrics over merged Head-Shot events."""
    outcomes: dict[str, int] = {k: 0 for k in _CANONICAL_OUTCOMES}
    latencies_t1: list[float] = []
    latencies_t2: list[float] = []
    pack_bytes_list: list[int] = []
    reason_counts: dict[str, int] = {}
    workspaces: set[str] = set()
    legacy_count = 0

    t2_calls = 0
    t2_accepted = 0
    t2_rejected = 0
    t2_timeout = 0
    t2_no_auth = 0
    t2_cache_hit = 0
    t2_error = 0
    t2_status_counts: dict[str, int] = {}

    # Dedupe hit-rate runs by (sid, pack_hash) or (sid, invocation_num>0) so
    # reused/MITM mirror entries never double-count hits.
    seen_hash_keys: set[tuple[str, str]] = set()
    seen_inv_keys: set[tuple[str, int]] = set()
    dedup_total_runs = 0
    dedup_injected_runs = 0
    dedup_injected_by_outcome: dict[str, int] = {
        "injected_extracted": 0,
        "injected_inferred_t1": 0,
        "injected_inferred_t2": 0,
    }

    # Process chronologically (oldest first) for clean first-occurrence dedupe
    for ev in reversed(events):
        outcome = str(ev.get("outcome") or "skipped")
        if outcome not in outcomes:
            outcome = "skipped"
        outcomes[outcome] += 1

        if ev.get("legacy"):
            legacy_count += 1
        ws = str(ev.get("workspace") or "").strip()
        if ws:
            workspaces.add(ws)

        lat = float(ev.get("latency_ms") or 0.0)
        if not ev.get("reused") and lat > 0:
            latencies_t1.append(lat)
        elif not ev.get("reused") and outcome != "skipped":
            latencies_t1.append(lat)

        pb = int(ev.get("pack_bytes") or 0)
        if pb > 0 and outcome in ("injected_extracted", "injected_inferred_t1", "injected_inferred_t2", "reused"):
            pack_bytes_list.append(pb)

        if outcome in ("abstained", "skipped", "error"):
            rsn = (
                str(ev.get("abstain_reason") or "").strip()
                or str(ev.get("skipped_reason") or "").strip()
                or outcome
            )
            reason_counts[rsn] = reason_counts.get(rsn, 0) + 1

        t2 = ev.get("tier2") if isinstance(ev.get("tier2"), Mapping) else {}
        t2_st = str(t2.get("status") or "").strip().lower()
        t2_att = bool(t2.get("attempted") or t2_st)
        if t2_att:
            t2_calls += 1
            if t2_st:
                t2_status_counts[t2_st] = t2_status_counts.get(t2_st, 0) + 1
            t2_accepted += int(t2.get("accepted") or 0)
            t2_rejected += int(t2.get("rejected") or 0)
            if t2.get("cache_hit") or t2_st == "cache_hit":
                t2_cache_hit += 1
            if "timeout" in t2_st:
                t2_timeout += 1
            if "no_auth" in t2_st or "unauth" in t2_st:
                t2_no_auth += 1
            if "error" in t2_st or "fail" in t2_st:
                t2_error += 1
            t2_m = float(t2.get("ms") or 0.0)
            if t2_m > 0:
                latencies_t2.append(t2_m)

        # Dedupe run accounting for hit-rate
        sid = str(ev.get("sid") or "")
        ph = str(ev.get("pack_hash") or "")
        inv = ev.get("invocation_num") if isinstance(ev.get("invocation_num"), int) else None
        is_injected = outcome in ("injected_extracted", "injected_inferred_t1", "injected_inferred_t2")

        is_dup_run = False
        if outcome == "reused":
            if ph and (sid, ph) in seen_hash_keys:
                is_dup_run = True
        elif str(ev.get("event_type") or "") == "mitm":
            if ph and (sid, ph) in seen_hash_keys:
                is_dup_run = True
            elif inv is not None and inv > 0 and (sid, inv) in seen_inv_keys:
                is_dup_run = True
        elif is_injected and ph and (sid, ph) in seen_hash_keys and inv is not None and inv > 0 and (sid, inv) in seen_inv_keys:
            is_dup_run = True

        if not is_dup_run:
            dedup_total_runs += 1
            if is_injected:
                dedup_injected_runs += 1
                dedup_injected_by_outcome[outcome] = dedup_injected_by_outcome.get(outcome, 0) + 1
            elif outcome == "reused":
                dedup_injected_runs += 1

        if ph and (is_injected or outcome == "reused"):
            seen_hash_keys.add((sid, ph))
        if inv is not None and inv > 0:
            seen_inv_keys.add((sid, inv))

    hit_rate = round(dedup_injected_runs / dedup_total_runs, 4) if dedup_total_runs > 0 else 0.0
    top_reasons = [
        {"reason": k, "count": v}
        for k, v in sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
    ]
    avg_t1 = round(sum(latencies_t1) / len(latencies_t1), 2) if latencies_t1 else 0.0
    avg_t2 = round(sum(latencies_t2) / len(latencies_t2), 2) if latencies_t2 else 0.0
    avg_bytes = int(round(sum(pack_bytes_list) / len(pack_bytes_list))) if pack_bytes_list else 0

    return {
        "total_events": len(events),
        "total_runs": dedup_total_runs,
        "injected_runs": dedup_injected_runs,
        "hit_rate": hit_rate,
        "outcomes": outcomes,
        "dedup_injected_outcomes": dedup_injected_by_outcome,
        "latency_ms": {
            "p50": _percentile(latencies_t1, 50.0),
            "p95": _percentile(latencies_t1, 95.0),
            "avg": avg_t1,
        },
        "tier2": {
            "calls": t2_calls,
            "accepted": t2_accepted,
            "rejected": t2_rejected,
            "timeout": t2_timeout,
            "no_auth": t2_no_auth,
            "cache_hit": t2_cache_hit,
            "error": t2_error,
            "p50_ms": _percentile(latencies_t2, 50.0),
            "p95_ms": _percentile(latencies_t2, 95.0),
            "avg_ms": avg_t2,
            "status_counts": t2_status_counts,
        },
        "avg_pack_bytes": avg_bytes,
        "top_reasons": top_reasons,
        "distinct_workspaces": len(workspaces),
        "workspaces": sorted(workspaces),
        "legacy_count": legacy_count,
    }


def _event_matches_filter(ev: Mapping[str, Any], status_filter: str) -> bool:
    flt = str(status_filter or "all").strip().lower()
    if not flt or flt == "all":
        return True
    outcome = str(ev.get("outcome") or "").strip().lower()
    if flt == "injected":
        return outcome in ("injected_extracted", "injected_inferred_t1", "injected_inferred_t2", "reused")
    if flt == "extracted":
        return outcome == "injected_extracted"
    if flt == "inferred_t1":
        return outcome == "injected_inferred_t1"
    if flt == "tier2":
        t2 = ev.get("tier2") if isinstance(ev.get("tier2"), Mapping) else {}
        return outcome == "injected_inferred_t2" or bool(t2.get("attempted") or t2.get("status"))
    if flt == "reused":
        return outcome == "reused" or bool(ev.get("reused"))
    if flt in ("abstained", "skipped", "error"):
        return outcome == flt
    return True


def _event_matches_query(ev: Mapping[str, Any], query: str) -> bool:
    q = str(query or "").strip().lower()
    if not q:
        return True
    haystack_parts = [
        str(ev.get("prompt_preview") or ""),
        str(ev.get("workspace") or ""),
        str(ev.get("workspace_path") or ""),
        str(ev.get("outcome") or ""),
        str(ev.get("source") or ""),
        str(ev.get("abstain_reason") or ""),
        str(ev.get("skipped_reason") or ""),
        str(ev.get("note") or ""),
        str((ev.get("tier2") or {}).get("status") or ""),
    ]
    for item in ev.get("targets") or []:
        if isinstance(item, Mapping):
            haystack_parts.append(str(item.get("path") or ""))
            haystack_parts.append(str(item.get("qualname") or ""))
    for item in ev.get("candidates") or []:
        if isinstance(item, Mapping):
            haystack_parts.append(str(item.get("path") or ""))
            haystack_parts.append(str(item.get("qualname") or ""))
    for tst in ev.get("tests") or []:
        haystack_parts.append(str(tst or ""))
    haystack = " ".join(haystack_parts).lower()
    return q in haystack


def load_headshot_log(
    *,
    data_dir: Path | str | None = None,
    collab_dir: Path | str | None = None,
    limit: int = 100,
    status_filter: str = "all",
    query: str = "",
) -> dict[str, Any]:
    """Load Head-Shot events (with legacy ``auto_route.jsonl`` fallback), dedupe, filter & summarize."""
    eff_limit = max(1, min(500, int(limit or 100)))
    ddir = cbm_index.resolve_cbm_index_data_dir(data_dir)
    events_path, _ = resolve_headshot_events_paths(ddir)

    raw_primary = _read_jsonl_tail(events_path, max_lines=_EVENTS_MAX_COUNT)
    primary_events = [_normalize_loaded_event(r) for r in raw_primary]

    cdir = Path(collab_dir) if collab_dir is not None else (ddir / "collab")
    legacy_path = cdir / "auto_route.jsonl"
    legacy_events: list[dict[str, Any]] = []
    if legacy_path.is_file():
        for raw in _read_jsonl_tail(legacy_path, max_lines=600):
            conv = _convert_legacy_auto_route_record(raw)
            if conv is not None:
                legacy_events.append(conv)

    merged = _merge_headshot_events_dedup(primary_events, legacy_events)
    summary = summarize_headshot_events(merged)

    filtered = [
        ev
        for ev in merged
        if _event_matches_filter(ev, status_filter) and _event_matches_query(ev, query)
    ]
    return {
        "ok": True,
        "summary": summary,
        "events": filtered[:eff_limit],
        "total_matched": len(filtered),
        "limit": eff_limit,
        "filter": str(status_filter or "all").strip().lower() or "all",
        "query": str(query or "").strip(),
    }
