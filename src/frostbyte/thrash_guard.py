"""Advisory runtime repeat detection; persist only hashes and counters."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

DEFAULT_THRESHOLD = 3
REPEAT_COOLDOWN = 2
STALE_SECONDS = 1800.0
_SQLITE_BUSY_TIMEOUT_MS = 2000
_HEREDOC = re.compile(r"(<<[-~]?[ \t]*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?[^\n]*\n).*?\n[ \t]*\2(?=[ \t]*\r?$)", re.S | re.M)
_HERE_STRING = re.compile(r"(@['\"])\r?\n.*?\r?\n(['\"]@)", re.S)
_COMMAND_TOKEN = re.compile(r'''"(?:[`\\].|[^"`\\])*"|'(?:''|[^'])*'|\s+''', re.S)
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_HASH = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class ThrashDecision:
    nudge: str | None
    kind: str
    streak: int


_QUIET = ThrashDecision(None, "", 0)


def normalize_command(tool_name: str, command: str) -> str:
    normalized = _HEREDOC.sub(r"\1<body>\n\2", command.strip())
    normalized = _HERE_STRING.sub(r"\1<body>\2", normalized)
    # Preserve argument boundaries and whitespace inside quoted literals.
    normalized = _COMMAND_TOKEN.sub(lambda m: " " if m.group().isspace() else m.group(), normalized).strip()
    tool = "cmd" if tool_name in {"cmd", "run_command", "fb_diagnose"} else tool_name
    return f"{tool}:{normalized}" if normalized else ""


def normalize_output_for_hash(output: str) -> str:
    if "#< CLIXML" in output or "<Objs " in output:
        from .condenser import strip_clixml
        output = strip_clixml(output)
    output = _ANSI.sub("", output).replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in output.split("\n"):
        line = line.rstrip()
        if line.startswith(("[fb_diagnose ", "[fb_apply_edits ", "[frostbyte:")):
            line = re.sub(r"\b\d+ms\b", "<ms>", line)
            line = re.sub(r"\bsource_id=\d+\b", "source_id=<id>", line)
            line = re.sub(r"\bsource #\d+\b", "source #<id>", line)
        elif re.fullmatch(r"Duration: \d+(?:\.\d+)?s", line):
            line = "Duration: <s>"
        elif re.match(r"^[= ]*\d+ (?:passed|failed|errors?|skipped|deselected|warnings?|xfailed|xpassed)\b", line):
            line = re.sub(r"\bin \d+(?:\.\d+)?s(?=[ =]*$)", "in <s>", line)
        lines.append(line)
    return "\n".join(lines).rstrip("\n")


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def output_digest(output: str) -> str:
    return hash_text(normalize_output_for_hash(output))


def scope_key(session_id: str | None, cwd: str | None) -> str:
    sid = str(session_id or "").strip() or "default"
    try:
        directory = str(Path(cwd or ".").resolve())
    except OSError:
        directory = str(cwd or "")
    return hash_text(f"{sid}\0{os.path.normcase(directory)}")


def append_nudge_within_budget(text: str, nudge: str | None, *, max_bytes: int | None = None) -> str:
    if not nudge:
        return text
    suffix = ("\n" if text else "") + nudge
    if max_bytes is None:
        return text + suffix
    # The producer owns the body budget; an advisory must never evict evidence.
    return text + suffix if len((text + suffix).encode("utf-8", errors="replace")) <= max_bytes else text


@contextmanager
def _transaction(db_path: Path) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=_SQLITE_BUSY_TIMEOUT_MS / 1000)) as conn:
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS cmd_streaks (
                scope_key TEXT NOT NULL, cmd_hash TEXT NOT NULL, output_hash TEXT NOT NULL,
                identical_streak INTEGER NOT NULL, identical_nudged INTEGER NOT NULL,
                fail_streak INTEGER NOT NULL, fail_nudged INTEGER NOT NULL, last_ts REAL NOT NULL,
                PRIMARY KEY (scope_key, cmd_hash))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS scope_cascade (
                scope_key TEXT PRIMARY KEY, cascade_fails INTEGER NOT NULL,
                cascade_nudged INTEGER NOT NULL, last_ts REAL NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS scope_cooldown (
                scope_key TEXT PRIMARY KEY, remaining INTEGER NOT NULL, last_ts REAL NOT NULL)""")
            yield conn


def check_thrash(
    *, db_path: Path, tool_name: str, command: str, output: str, exit_code: int,
    session_id: str | None = None, cwd: str | None = None, threshold: int = DEFAULT_THRESHOLD,
    repeat_cooldown: int = REPEAT_COOLDOWN, stale_seconds: float = STALE_SECONDS,
    now: float | None = None, output_hash: str | None = None,
) -> ThrashDecision:
    """Observe one completed tool call; return at most one advisory reminder."""
    try:
        normalized = normalize_command(tool_name, command)
        if not normalized:
            return _QUIET
        skey, cmd_hash = scope_key(session_id, cwd), hash_text(normalized)
        digest = output_hash if isinstance(output_hash, str) and _HASH.fullmatch(output_hash) else output_digest(output)
        # Never persist caller-controlled bytes, even a token shaped like a digest.
        out_hash = hash_text(f"observation:v2:{int(exit_code) != 0}:{digest}")
        ts = time.time() if now is None else float(now)
        failed = int(exit_code) != 0
        threshold, cooldown = max(2, int(threshold)), max(1, int(repeat_cooldown))

        def due(streak: int, nudged: int) -> bool:
            return streak >= threshold and (not nudged or streak >= nudged + cooldown)

        with _transaction(db_path) as conn:
            row = conn.execute(
                "SELECT output_hash, identical_streak, identical_nudged, fail_streak, fail_nudged, last_ts "
                "FROM cmd_streaks WHERE scope_key=? AND cmd_hash=?", (skey, cmd_hash),
            ).fetchone()
            if row and ts - row[5] > stale_seconds:
                row = None
            same, same_nudged = (row[1] + 1, row[2]) if row and row[0] == out_hash else (1, 0)
            fail, fail_nudged = ((row[3] + 1, row[4]) if row else (1, 0)) if failed else (0, 0)
            cascade_row = conn.execute(
                "SELECT cascade_fails, cascade_nudged, last_ts FROM scope_cascade WHERE scope_key=?", (skey,),
            ).fetchone()
            if not failed:
                cascade, cascade_nudged = 0, 0
            elif cascade_row and ts - cascade_row[2] <= stale_seconds:
                cascade, cascade_nudged = cascade_row[0] + 1, cascade_row[1]
            else:
                cascade, cascade_nudged = 1, 0

            last = conn.execute("SELECT remaining, last_ts FROM scope_cooldown WHERE scope_key=?", (skey,)).fetchone()
            remaining = last[0] if last and ts - last[1] <= stale_seconds else 0
            decision = _QUIET
            if not remaining and due(same, same_nudged):
                same_nudged = same
                if failed:
                    if fail >= threshold:
                        fail_nudged = max(fail_nudged, fail)
                    if cascade >= threshold:
                        cascade_nudged = max(cascade_nudged, cascade)
                    note = f"identical failing output {same}x for same command — stop repeating; inspect root cause or change approach."
                else:
                    note = f"identical output {same}x for same command — reuse prior output instead of re-running."
                decision = ThrashDecision(f"[frostbyte thrash-guard: {note}]", "identical_output", same)
            elif not remaining and failed and due(fail, fail_nudged):
                fail_nudged = fail
                if cascade >= threshold:
                    cascade_nudged = max(cascade_nudged, cascade)
                note = f"same command failed {fail}x in this session without passing — pause edits, step back, and verify root cause."
                decision = ThrashDecision(f"[frostbyte thrash-guard: {note}]", "burn_fail", fail)
            elif not remaining and failed and due(cascade, cascade_nudged):
                cascade_nudged = cascade
                note = f"{cascade} consecutive failing tool/command calls — stop chaining retries and reassess before running another command."
                decision = ThrashDecision(f"[frostbyte thrash-guard: {note}]", "cascade_fail", cascade)

            conn.execute("INSERT OR REPLACE INTO cmd_streaks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (skey, cmd_hash, out_hash, same, same_nudged, fail, fail_nudged, ts))
            conn.execute("INSERT OR REPLACE INTO scope_cascade VALUES (?, ?, ?, ?)",
                         (skey, cascade, cascade_nudged, ts))
            conn.execute("INSERT OR REPLACE INTO scope_cooldown VALUES (?, ?, ?)",
                         (skey, cooldown - 1 if decision.nudge else max(0, remaining - 1), ts))
            cutoff = ts - max(stale_seconds * 4, 86400)
            conn.execute("DELETE FROM cmd_streaks WHERE last_ts < ?", (cutoff,))
            conn.execute("DELETE FROM scope_cooldown WHERE last_ts < ?", (cutoff,))
            conn.execute("DELETE FROM scope_cascade WHERE last_ts < ?", (cutoff,))
        return decision
    except Exception:
        return _QUIET


def record_thrash_success(
    db_path: Path, *, session_id: str | None = None, cwd: str | None = None,
    command: str | None = None, edit_target: str | None = None, now: float | None = None,
) -> None:
    """Reset failure counters without treating successful edits as repeats."""
    try:
        skey = scope_key(session_id, cwd)
        ts = time.time() if now is None else float(now)
        with _transaction(db_path) as conn:
            conn.execute("INSERT OR REPLACE INTO scope_cascade VALUES (?, 0, 0, ?)", (skey, ts))
            conn.execute("UPDATE scope_cooldown SET remaining=max(0, remaining-1) WHERE scope_key=?", (skey,))
            if edit_target:
                conn.execute("DELETE FROM cmd_streaks WHERE scope_key=? AND cmd_hash=?",
                             (skey, hash_text(normalize_command("fb_apply_edits", edit_target))))
            normalized = normalize_command("cmd", command or "")
            if normalized:
                conn.execute("DELETE FROM cmd_streaks WHERE scope_key=? AND cmd_hash=?", (skey, hash_text(normalized)))
    except Exception:
        pass


def reset_thrash_scope(db_path: Path, *, session_id: str | None = None, cwd: str | None = None) -> None:
    try:
        skey = scope_key(session_id, cwd)
        with _transaction(db_path) as conn:
            conn.execute("DELETE FROM cmd_streaks WHERE scope_key=?", (skey,))
            conn.execute("DELETE FROM scope_cooldown WHERE scope_key=?", (skey,))
            conn.execute("DELETE FROM scope_cascade WHERE scope_key=?", (skey,))
    except Exception:
        pass
