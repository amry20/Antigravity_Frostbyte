"""Offline Antigravity transcript.jsonl benchmark analyzer for FrostByte."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass
class TranscriptStats:
    path: str
    lines: int
    turns: int
    tool_calls: int
    fb_tool_calls: int
    tool_return_bytes: int
    uses_frostbyte: bool


def find_transcripts(root: Path | None = None, limit: int = 50) -> list[Path]:
    """Locate Antigravity ``transcript.jsonl`` files on disk."""
    base = root or (Path.home() / ".gemini" / "antigravity" / "brain")
    if not base.exists():
        return []
    if base.is_file():
        return [base]
    found = sorted(
        base.rglob("transcript.jsonl"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    return found[: max(1, limit)]


def analyze_transcript(path: Path) -> TranscriptStats:
    """Summarize turns, tool calls, and tool-return bytes for one transcript."""
    lines = 0
    turns = 0
    tool_calls = 0
    fb_tool_calls = 0
    tool_return_bytes = 0
    input_tokens = 0
    cache_read_tokens = 0
    output_tokens = 0
    uses_frostbyte = False

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            lines += 1
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue

            role = str(rec.get("role") or rec.get("type") or "").lower()
            if role in {"model", "assistant", "planner_response"} or rec.get("model"):
                turns += 1

            input_tokens += int(rec.get("input_tokens") or 0)
            cache_read_tokens += int(rec.get("cache_read_tokens") or 0)
            output_tokens += int(rec.get("output_tokens") or 0)

            text_blob = json.dumps(rec, ensure_ascii=False)
            if "[frostbyte:" in text_blob or '"fb_' in text_blob:
                uses_frostbyte = True

            # Antigravity native transcript.jsonl format: tool_calls list & content on tool_result
            tc_list = rec.get("tool_calls")
            if isinstance(tc_list, list):
                for tc in tc_list:
                    tool_calls += 1
                    name = str((tc.get("name") if isinstance(tc, dict) else tc) or "")
                    if name.startswith("fb_") or "frostbyte" in name.lower():
                        fb_tool_calls += 1
                        uses_frostbyte = True
            if role in {"tool_result", "tool_response"} or (rec.get("source") == "tool" and rec.get("content")):
                content = rec.get("content")
                if content is not None:
                    tool_return_bytes += len(str(content).encode("utf-8"))

            # Gemini / generic JSONL format: parts with functionCall / functionResponse
            parts = rec.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    fc = part.get("functionCall")
                    if isinstance(fc, dict):
                        tool_calls += 1
                        name = str(fc.get("name") or "")
                        if name.startswith("fb_") or "frostbyte" in json.dumps(fc).lower():
                            fb_tool_calls += 1
                            uses_frostbyte = True
                    fr = part.get("functionResponse")
                    if isinstance(fr, dict):
                        tool_return_bytes += len(json.dumps(fr, ensure_ascii=False).encode("utf-8"))
            elif not isinstance(tc_list, list) and (rec.get("tool_name") or rec.get("name")):
                tool_calls += 1
                name = str(rec.get("tool_name") or rec.get("name") or "")
                if name.startswith("fb_"):
                    fb_tool_calls += 1
                    uses_frostbyte = True

    return TranscriptStats(
        path=str(path),
        lines=lines,
        turns=turns,
        tool_calls=tool_calls,
        fb_tool_calls=fb_tool_calls,
        tool_return_bytes=tool_return_bytes,
        uses_frostbyte=uses_frostbyte,
    )


def run_benchmark(paths: list[Path]) -> dict[str, Any]:
    """Analyze a list of transcripts and compute baseline vs FrostByte comparison."""
    items = [analyze_transcript(p) for p in paths if p.is_file()]
    fb = [x for x in items if x.uses_frostbyte]
    base = [x for x in items if not x.uses_frostbyte]

    def _agg(group: list[TranscriptStats]) -> dict[str, Any]:
        if not group:
            return {"sessions": 0, "turns": 0, "tool_calls": 0, "tool_return_kb": 0.0, "turns_per_10_tools": 0.0}
        t = sum(x.turns for x in group)
        tc = sum(x.tool_calls for x in group)
        kb = round(sum(x.tool_return_bytes for x in group) / 1024.0, 1)
        t10 = round((t / tc) * 10.0, 2) if tc > 0 else 0.0
        return {
            "sessions": len(group),
            "turns": t,
            "tool_calls": tc,
            "fb_tool_calls": sum(x.fb_tool_calls for x in group),
            "tool_return_kb": kb,
            "turns_per_10_tools": t10,
        }

    return {
        "total_sessions": len(items),
        "with_frostbyte": _agg(fb),
        "baseline": _agg(base),
        "sessions": [asdict(x) for x in items[:20]],
    }


def format_benchmark_report(report: dict[str, Any]) -> str:
    fb = report["with_frostbyte"]
    base = report["baseline"]
    lines = [
        f"FrostByte Offline Transcript Benchmark ({report['total_sessions']} session(s))",
        f"- With FrostByte : {fb['sessions']} sessions | {fb['turns']} turns | {fb['tool_calls']} tools ({fb.get('fb_tool_calls', 0)} fb_*) | {fb['tool_return_kb']} KB | {fb['turns_per_10_tools']} turns/10 tools",
        f"- Baseline       : {base['sessions']} sessions | {base['turns']} turns | {base['tool_calls']} tools | {base['tool_return_kb']} KB | {base['turns_per_10_tools']} turns/10 tools",
    ]
    return "\n".join(lines)
