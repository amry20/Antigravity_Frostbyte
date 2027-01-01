"""Inspect and selectively strip persistent static prompt components in MITM requests."""

from __future__ import annotations

import copy
from collections import OrderedDict
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

PROMPT_CATALOG_FILENAME = "prompt_catalog.json"
CODEX_PROMPT_CATALOG_FILENAME = "codex_prompt_catalog.json"
PINNED_SYSTEM_FILENAME = "pinned_system.json"
TOOL_DESC_CACHE_FILENAME = "tool_desc_cache.json"

# Recognized Antigravity / IDE / Codex static XML prompt tags (used both for categorization
# and to avoid touching ordinary user messages in contents[0]).
KNOWN_STATIC_XML_TAGS = frozenset({
    "identity",
    "artifacts",
    "conversation_transcript",
    "guidelines",
    "communication_style",
    "slash_commands",
    "messaging",
    "mcp_servers",
    "subagents",
    "skills",
    "featured_plugins",
    "user_rules",
    "user_information",
    "workflows",
    "rules",
    "memory",
    "knowledge_items",
    # Codex / OpenAI system instruction tags
    "permissions instructions",
    "skills_instructions",
    "collaboration_mode",
    "apps_instructions",
    "environment_context",
    "AGENTS.md",
    "user_instructions",
    "personality",
    "INSTRUCTIONS",
    "multi_agent_role",
    "multi_agent_mode",
    "codex_apps_client_time_context",
})

_OPEN_TAG_RE = re.compile(r"^[ \t]*<([a-zA-Z][a-zA-Z0-9_ .-]{1,64})>([ \t]*(?:\r?\n|$))?", re.MULTILINE)
_SKILL_LINE_RE = re.compile(r"^- ([a-zA-Z0-9_.:-]+)\s+\(([^)]+)\):\s*(.+)$")
_CODEX_SKILL_LINE_RE = re.compile(r"^- ([a-zA-Z0-9_.:-]+):\s*(.+)$")
_SUBAGENT_LINE_RE = re.compile(r"^- ([a-zA-Z0-9_.:-]+):\s*(.+)$")
_MCP_SERVER_HDR_RE = re.compile(r"^# ([^\r\n]+)$", re.MULTILINE)
_FENCE_RE = re.compile(r"```[\s\S]*?```")
_RULE_OPEN_RE = re.compile(r"^[ \t]*<RULE\[([^\]]+)\]>[ \t]*$", re.MULTILINE)


def _sha10(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:10]


def _short_preview(text: str, max_len: int = 130) -> str:
    collapsed = " ".join((text or "").split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def _find_top_level_xml_blocks(text: str) -> list[tuple[str, int, int, int, int]]:
    """Return ``[(tag, start, end, inner_start, inner_end), ...]`` for top-level XML blocks."""
    if not text or "<" not in text:
        return []
    blocks: list[tuple[str, int, int, int, int]] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _OPEN_TAG_RE.search(text, pos)
        if not m:
            break
        tag = m.group(1)
        standalone = m.group(2) is not None
        if not standalone and tag not in KNOWN_STATIC_XML_TAGS:
            pos = m.end()
            continue
        if standalone:
            close_re = re.compile(rf"^[ \t]*</{re.escape(tag)}>[ \t]*(?:\r?\n|$)", re.MULTILINE)
        else:
            close_re = re.compile(rf"</{re.escape(tag)}>[ \t]*(?:\r?\n|$)", re.MULTILINE)
        inner_start = m.end()
        cm = close_re.search(text, inner_start)
        if not cm:
            pos = m.end()
            continue
        blocks.append((tag, m.start(), cm.end(), inner_start, cm.start()))
        pos = cm.end()
    return blocks


def _parse_bullet_entries(
    inner: str,
    line_re: re.Pattern[str],
    *,
    header_hint: str | None = None,
) -> list[tuple[str, str, int, int]]:
    """Parse ``- name ...`` multi-line bullet blocks inside ``inner``.

    Returns ``[(name, desc, rel_start, rel_end), ...]``.
    """
    lines = inner.splitlines(keepends=True)
    offsets: list[int] = []
    cur = 0
    for ln in lines:
        offsets.append(cur)
        cur += len(ln)

    active = header_hint is None
    entries: list[tuple[str, str, int, int]] = []
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not active:
            if header_hint and header_hint in stripped:
                active = True
            i += 1
            continue
        m = line_re.match(lines[i].rstrip("\r\n"))
        if not m:
            i += 1
            continue
        name = m.group(1).strip()
        desc = m.group(m.lastindex or 1).strip()
        start_off = offsets[i]
        j = i + 1
        while j < len(lines):
            nxt = lines[j]
            nxt_stripped = nxt.strip()
            if not nxt_stripped:
                break
            if line_re.match(nxt.rstrip("\r\n")):
                break
            if nxt_stripped.startswith("#") or nxt_stripped.startswith("<"):
                break
            j += 1
        end_off = offsets[j] if j < len(lines) else len(inner)
        entries.append((name, desc, start_off, end_off))
        i = j
    return entries


def _parse_mcp_servers(inner: str) -> list[tuple[str, str, int, int]]:
    """Parse ``# <serverName>`` sections inside ``<mcp_servers>``."""
    all_matches = list(_MCP_SERVER_HDR_RE.finditer(inner))
    if not all_matches:
        return []
    fences = [(fm.start(), fm.end()) for fm in _FENCE_RE.finditer(inner)]

    def _in_fence(pos: int) -> bool:
        return any(fs <= pos < fe for fs, fe in fences)

    outside = [m for m in all_matches if not _in_fence(m.start())]
    if outside:
        matches = outside
        limit = len(inner)
    else:
        matches = [m for m in all_matches if m.group(1).strip() != "<serverName>"]
        if not matches:
            return []
        fence_end = inner.rfind("```")
        limit = fence_end if fence_end > matches[-1].start() else len(inner)

    entries: list[tuple[str, str, int, int]] = []
    for idx, m in enumerate(matches):
        name = m.group(1).strip()
        start_off = m.start()
        end_off = matches[idx + 1].start() if idx + 1 < len(matches) else limit
        block = inner[start_off:end_off]
        eager_n = 0
        lazy_n = 0
        mode = ""
        for raw_ln in block.splitlines()[1:]:
            s = raw_ln.strip()
            if not s or s.startswith("```"):
                continue
            if s == "Eager:":
                mode = "eager"
            elif s == "Lazy:":
                mode = "lazy"
            elif mode == "eager":
                eager_n += 1
            elif mode == "lazy":
                lazy_n += 1
        parts_desc = []
        if eager_n:
            parts_desc.append(f"{eager_n} eager")
        if lazy_n:
            parts_desc.append(f"{lazy_n} lazy")
        desc = (", ".join(parts_desc) + " tools") if parts_desc else "0 tools listed"
        entries.append((name, desc, start_off, end_off))
    return entries


def _parse_user_rules(inner: str) -> list[tuple[str, int, int]]:
    """Parse ``<RULE[label]>...</RULE[label]>`` blocks inside ``<user_rules>``."""
    entries: list[tuple[str, int, int]] = []
    pos = 0
    n = len(inner)
    while pos < n:
        m = _RULE_OPEN_RE.search(inner, pos)
        if not m:
            break
        label = m.group(1).strip()
        close_re = re.compile(rf"^[ \t]*</RULE\[{re.escape(label)}\]>[ \t]*(?:\r?\n|$)", re.MULTILINE)
        cm = close_re.search(inner, m.end())
        if not cm:
            pos = m.end()
            continue
        entries.append((label, m.start(), cm.end()))
        pos = cm.end()
    return entries


def _inspect_text_blocks(
    text: str,
    *,
    source: str,
    require_known_tags: bool,
    components: list[dict[str, Any]],
    seen_ids: set[str],
) -> int:
    """Extract top-level XML blocks and nested skills/mcp_servers/rules/subagents."""
    blocks = _find_top_level_xml_blocks(text)
    if require_known_tags:
        blocks = [b for b in blocks if b[0] in KNOWN_STATIC_XML_TAGS]
        if not blocks:
            return 0

    def _add(item: dict[str, Any]) -> None:
        cid = item["id"]
        if cid in seen_ids:
            return
        seen_ids.add(cid)
        components.append(item)

    covered = 0
    for tag, start, end, inner_start, inner_end in blocks:
        block_text = text[start:end]
        inner_text = text[inner_start:inner_end]
        covered += len(block_text)
        parent_id = f"sys:{tag}"

        preview = "(user rules redacted)" if tag == "user_rules" else _short_preview(inner_text)
        _add({
            "id": parent_id,
            "category": "system_block",
            "name": tag,
            "source": source,
            "parent": "",
            "chars": len(block_text),
            "est_tokens": max(1, len(block_text) // 4),
            "hash": _sha10(block_text),
            "description": preview,
            "removable": True,
        })

        if tag in {"skills", "skills_instructions"}:
            skill_entries = _parse_bullet_entries(
                inner_text, _SKILL_LINE_RE, header_hint="Available skills:"
            )
            if not skill_entries:
                skill_entries = _parse_bullet_entries(
                    inner_text, _CODEX_SKILL_LINE_RE, header_hint="Available skills"
                )
            for sname, sdesc, r_s, r_e in skill_entries:
                seg = inner_text[r_s:r_e]
                _add({
                    "id": f"skill:{sname}",
                    "category": "skill",
                    "name": sname,
                    "source": source,
                    "parent": parent_id,
                    "chars": len(seg),
                    "est_tokens": max(1, len(seg) // 4),
                    "hash": _sha10(seg),
                    "description": _short_preview(sdesc),
                    "removable": True,
                })
        elif tag == "mcp_servers":
            for mname, mdesc, r_s, r_e in _parse_mcp_servers(inner_text):
                seg = inner_text[r_s:r_e]
                _add({
                    "id": f"mcp_server:{mname}",
                    "category": "mcp_server",
                    "name": mname,
                    "source": source,
                    "parent": parent_id,
                    "chars": len(seg),
                    "est_tokens": max(1, len(seg) // 4),
                    "hash": _sha10(seg),
                    "description": mdesc,
                    "removable": True,
                })
        elif tag == "user_rules":
            for rlabel, r_s, r_e in _parse_user_rules(inner_text):
                seg = inner_text[r_s:r_e]
                _add({
                    "id": f"rule:{rlabel}",
                    "category": "user_rule",
                    "name": rlabel,
                    "source": source,
                    "parent": parent_id,
                    "chars": len(seg),
                    "est_tokens": max(1, len(seg) // 4),
                    "hash": _sha10(seg),
                    "description": "(redacted user rule)",
                    "removable": True,
                })
        elif tag == "subagents":
            for aname, adesc, r_s, r_e in _parse_bullet_entries(
                inner_text, _SUBAGENT_LINE_RE, header_hint="Available subagents:"
            ):
                seg = inner_text[r_s:r_e]
                _add({
                    "id": f"subagent:{aname}",
                    "category": "subagent",
                    "name": aname,
                    "source": source,
                    "parent": parent_id,
                    "chars": len(seg),
                    "est_tokens": max(1, len(seg) // 4),
                    "hash": _sha10(seg),
                    "description": _short_preview(adesc),
                    "removable": True,
                })

    if not require_known_tags:
        untagged_chars = max(0, len(text.strip()) - covered)
        if untagged_chars > 20:
            # Build untagged slice by removing matched block spans so hash tracks untagged drift
            chunks: list[str] = []
            cursor = 0
            for _, start, end, _, _ in blocks:
                if start > cursor:
                    chunks.append(text[cursor:start])
                cursor = end
            if cursor < len(text):
                chunks.append(text[cursor:])
            untagged_text = "".join(chunks).strip()
            if untagged_text:
                _add({
                    "id": "sys:untagged",
                    "category": "system_block",
                    "name": "untagged_system_text",
                    "source": source,
                    "parent": "",
                    "chars": len(untagged_text),
                    "est_tokens": max(1, len(untagged_text) // 4),
                    "hash": _sha10(untagged_text),
                    "description": _short_preview(untagged_text),
                    "removable": True,
                })
        return len(text)

    return covered


def _extract_system_parts(wrapper: dict[str, Any]) -> list[dict[str, Any]]:
    si = wrapper.get("systemInstruction")
    if isinstance(si, dict):
        parts = si.get("parts")
        if isinstance(parts, list):
            return [p for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
    return []


def _iter_leading_context_contents(contents: Any) -> list[tuple[int, dict[str, Any]]]:
    """Yield leading ``user``/``system`` messages before the first model or tool-call turn."""
    if not isinstance(contents, list):
        return []
    out: list[tuple[int, dict[str, Any]]] = []
    for idx, msg in enumerate(contents):
        if not isinstance(msg, dict):
            break
        role = str(msg.get("role") or "user").lower()
        if role not in {"user", "system"}:
            break
        parts = msg.get("parts")
        if isinstance(parts, list) and any(
            isinstance(p, dict) and ("functionCall" in p or "functionResponse" in p)
            for p in parts
        ):
            break
        out.append((idx, msg))
    return out


def inspect_prompt_components(
    wrapper: dict[str, Any],
    contents: list[Any] | None = None,
) -> dict[str, Any]:
    """Inspect persistent tools, system blocks, skills, MCP servers, rules, and subagents."""
    components: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    total_raw_chars = 0

    if isinstance(wrapper, dict):
        tools = wrapper.get("tools")
        if isinstance(tools, list):
            for entry in tools:
                if not isinstance(entry, dict):
                    continue
                fdecls = entry.get("functionDeclarations")
                if isinstance(fdecls, list):
                    for decl in fdecls:
                        if not isinstance(decl, dict):
                            continue
                        name = str(decl.get("name") or "").strip()
                        if not name:
                            continue
                        serialized = json.dumps(decl, ensure_ascii=False, separators=(",", ":"))
                        total_raw_chars += len(serialized)
                        cid = f"tool:{name}"
                        if cid in seen_ids:
                            continue
                        seen_ids.add(cid)
                        category = "mcp_tool" if name.lower().startswith(("mcp_", "mcp:", "fb_")) else "builtin_tool"
                        components.append({
                            "id": cid,
                            "category": category,
                            "name": name,
                            "source": "tools",
                            "parent": "",
                            "chars": len(serialized),
                            "est_tokens": max(1, len(serialized) // 4),
                            "hash": _sha10(serialized),
                            "description": _short_preview(str(decl.get("description") or "")),
                            "removable": True,
                        })
                else:
                    for key in entry:
                        k_str = str(key)
                        serialized = json.dumps({k_str: entry[key]}, ensure_ascii=False, separators=(",", ":"))
                        total_raw_chars += len(serialized)
                        cid = f"tool_entry:{k_str}"
                        if cid in seen_ids:
                            continue
                        seen_ids.add(cid)
                        components.append({
                            "id": cid,
                            "category": "tool_entry",
                            "name": k_str,
                            "source": "tools",
                            "parent": "",
                            "chars": len(serialized),
                            "est_tokens": max(1, len(serialized) // 4),
                            "hash": _sha10(serialized),
                            "description": f"Built-in Gemini tool capability ({k_str})",
                            "removable": True,
                        })

        for part in _extract_system_parts(wrapper):
            total_raw_chars += _inspect_text_blocks(
                part["text"],
                source="systemInstruction",
                require_known_tags=False,
                components=components,
                seen_ids=seen_ids,
            )

    for idx, msg in _iter_leading_context_contents(contents):
        cparts = msg.get("parts")
        if isinstance(cparts, list):
            for part in cparts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total_raw_chars += _inspect_text_blocks(
                        part["text"],
                        source=f"contents[{idx}]",
                        require_known_tags=True,
                        components=components,
                        seen_ids=seen_ids,
                    )

    counts: dict[str, int] = {"total": len(components)}
    for item in components:
        cat = item["category"]
        counts[cat] = counts.get(cat, 0) + 1
        item["share_pct"] = round((item["chars"] / total_raw_chars) * 100.0, 1) if total_raw_chars > 0 else 0.0

    return {
        "total_raw_chars": total_raw_chars,
        "total_raw_est_tokens": total_raw_chars // 4,
        "counts": counts,
        "components": components,
    }


def _apply_text_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    if not edits:
        return text
    ordered = sorted(edits, key=lambda s: (s[0], s[1]))
    out: list[str] = []
    cursor = 0
    for start, end, repl in ordered:
        if start < cursor:
            continue
        if start > cursor:
            out.append(text[cursor:start])
        if repl:
            out.append(repl)
        cursor = max(cursor, end)
    if cursor < len(text):
        out.append(text[cursor:])
    cleaned = "".join(out)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def _compact_first_sentence(text: str, max_chars: int = 96) -> str:
    # Manifest presentation is intentionally separate from tool contracts.
    collapsed = " ".join((text or "").split())
    if not collapsed:
        return ""
    m = re.match(r"^(.{24,}?[.!?])(?:\s|$)", collapsed)
    if m and len(m.group(1)) <= max_chars:
        return m.group(1)
    stripped = _EXAMPLE_TAIL_RE.sub("", collapsed).strip()
    if len(stripped) >= 24:
        collapsed = stripped
    if len(collapsed) <= max_chars:
        return collapsed
    cut = collapsed[:max_chars - 1].rstrip()
    if " " in cut:
        word_cut = cut.rsplit(" ", 1)[0].rstrip(",;:-")
        if len(word_cut) >= max_chars // 2:
            cut = word_cut
    return cut + "…"


def _compact_skills_inner(
    inner_text: str,
    disabled: set[str],
    stripped_ids: list[str],
) -> str | None:
    entries = _parse_bullet_entries(inner_text, _SKILL_LINE_RE, header_hint="Available skills:")
    if not entries:
        entries = _parse_bullet_entries(inner_text, _CODEX_SKILL_LINE_RE, header_hint="Available skills")
    if not entries:
        return None
    kept_lines: list[str] = []
    for sname, sdesc, _, _ in entries:
        cid = f"skill:{sname}"
        if cid in disabled:
            if cid not in stripped_ids:
                stripped_ids.append(cid)
            continue
        short_desc = _compact_first_sentence(sdesc, 96)
        kept_lines.append(f"- {sname}: {short_desc}" if short_desc else f"- {sname}")
    compacted = ("Available skills:\n" + "\n".join(kept_lines) + "\n") if kept_lines else ""
    if len(compacted) >= len(inner_text):
        return None
    return compacted


def _parse_mcp_server_tools(block: str) -> tuple[list[str], list[str]]:
    eager: list[str] = []
    lazy: list[str] = []
    mode = ""
    for raw_ln in block.splitlines()[1:]:
        s = raw_ln.strip()
        if not s or s.startswith("```"):
            continue
        if s == "Eager:":
            mode = "eager"
        elif s == "Lazy:":
            mode = "lazy"
        elif mode == "eager":
            eager.append(s)
        elif mode == "lazy":
            lazy.append(s)
    return eager, lazy


def _compact_mcp_servers_inner(
    inner_text: str,
    disabled: set[str],
    stripped_ids: list[str],
) -> str | None:
    entries = _parse_mcp_servers(inner_text)
    if not entries:
        return None
    kept_lines: list[str] = []
    for mname, _, r_s, r_e in entries:
        cid = f"mcp_server:{mname}"
        if cid in disabled:
            if cid not in stripped_ids:
                stripped_ids.append(cid)
            continue
        eager, lazy = _parse_mcp_server_tools(inner_text[r_s:r_e])
        parts: list[str] = []
        if eager:
            parts.append("eager: " + ", ".join(eager))
        if lazy:
            parts.append("lazy: " + ", ".join(lazy))
        if parts:
            kept_lines.append(f"- {mname} ({'; '.join(parts)})")
        else:
            kept_lines.append(f"- {mname}")
    compacted = ("MCP servers:\n" + "\n".join(kept_lines) + "\n") if kept_lines else ""
    if len(compacted) >= len(inner_text):
        return None
    return compacted


def _compact_subagents_inner(
    inner_text: str,
    disabled: set[str],
    stripped_ids: list[str],
) -> str | None:
    entries = _parse_bullet_entries(inner_text, _SUBAGENT_LINE_RE, header_hint="Available subagents:")
    if not entries:
        return None
    kept_lines: list[str] = []
    for aname, adesc, _, _ in entries:
        cid = f"subagent:{aname}"
        if cid in disabled:
            if cid not in stripped_ids:
                stripped_ids.append(cid)
            continue
        short_desc = _compact_first_sentence(adesc, 160)
        kept_lines.append(f"- {aname}: {short_desc}" if short_desc else f"- {aname}")
    compacted = ("Available subagents:\n" + "\n".join(kept_lines) + "\n") if kept_lines else ""
    if len(compacted) >= len(inner_text):
        return None
    return compacted


def _strip_text_components(
    text: str,
    disabled: set[str],
    *,
    require_known_tags: bool,
    stripped_ids: list[str],
    compact_manifests: bool = False,
    compacted_ids: list[str] | None = None,
) -> str:
    blocks = _find_top_level_xml_blocks(text)
    if require_known_tags:
        blocks = [b for b in blocks if b[0] in KNOWN_STATIC_XML_TAGS]
        if not blocks:
            return text

    edits: list[tuple[int, int, str]] = []
    strip_untagged = (not require_known_tags) and ("sys:untagged" in disabled)
    if strip_untagged:
        cursor = 0
        untagged_added = False
        for _, start, end, _, _ in blocks:
            if start > cursor and text[cursor:start].strip():
                edits.append((cursor, start, ""))
                untagged_added = True
            cursor = end
        if cursor < len(text) and text[cursor:].strip():
            edits.append((cursor, len(text), ""))
            untagged_added = True
        if untagged_added and "sys:untagged" not in stripped_ids:
            stripped_ids.append("sys:untagged")

    for tag, start, end, inner_start, inner_end in blocks:
        parent_id = f"sys:{tag}"
        if parent_id in disabled:
            edits.append((start, end, ""))
            if parent_id not in stripped_ids:
                stripped_ids.append(parent_id)
            continue

        inner_text = text[inner_start:inner_end]
        if tag in {"skills", "skills_instructions"}:
            if compact_manifests:
                compacted = _compact_skills_inner(inner_text, disabled, stripped_ids)
                if compacted is not None:
                    edits.append((inner_start, inner_end, compacted))
                    if compacted_ids is not None and parent_id not in compacted_ids:
                        compacted_ids.append(parent_id)
                    continue
            skill_entries = _parse_bullet_entries(
                inner_text, _SKILL_LINE_RE, header_hint="Available skills:"
            )
            if not skill_entries:
                skill_entries = _parse_bullet_entries(
                    inner_text, _CODEX_SKILL_LINE_RE, header_hint="Available skills"
                )
            for sname, _, r_s, r_e in skill_entries:
                cid = f"skill:{sname}"
                if cid in disabled:
                    edits.append((inner_start + r_s, inner_start + r_e, ""))
                    if cid not in stripped_ids:
                        stripped_ids.append(cid)
        elif tag == "mcp_servers":
            if compact_manifests:
                compacted = _compact_mcp_servers_inner(inner_text, disabled, stripped_ids)
                if compacted is not None:
                    edits.append((inner_start, inner_end, compacted))
                    if compacted_ids is not None and parent_id not in compacted_ids:
                        compacted_ids.append(parent_id)
                    continue
            for mname, _, r_s, r_e in _parse_mcp_servers(inner_text):
                cid = f"mcp_server:{mname}"
                if cid in disabled:
                    edits.append((inner_start + r_s, inner_start + r_e, ""))
                    if cid not in stripped_ids:
                        stripped_ids.append(cid)
        elif tag == "user_rules":
            for rlabel, r_s, r_e in _parse_user_rules(inner_text):
                cid = f"rule:{rlabel}"
                if cid in disabled:
                    edits.append((inner_start + r_s, inner_start + r_e, ""))
                    if cid not in stripped_ids:
                        stripped_ids.append(cid)
        elif tag == "subagents":
            if compact_manifests:
                compacted = _compact_subagents_inner(inner_text, disabled, stripped_ids)
                if compacted is not None:
                    edits.append((inner_start, inner_end, compacted))
                    if compacted_ids is not None and parent_id not in compacted_ids:
                        compacted_ids.append(parent_id)
                    continue
            for aname, _, r_s, r_e in _parse_bullet_entries(
                inner_text, _SUBAGENT_LINE_RE, header_hint="Available subagents:"
            ):
                cid = f"subagent:{aname}"
                if cid in disabled:
                    edits.append((inner_start + r_s, inner_start + r_e, ""))
                    if cid not in stripped_ids:
                        stripped_ids.append(cid)

    if not edits:
        return text
    return _apply_text_edits(text, edits)


_EXAMPLE_TAIL_RE = re.compile(
    r"\s+(?:Examples?|For example|e\.g\.,)\s*:.*$", re.IGNORECASE
)
_DROP_SCHEMA_KEYS = frozenset({"$schema"})
_GENERIC_SCHEMA_TITLES = frozenset({"object", "arguments", "parameters", "params", "input", "args"})
DEFAULT_TOOL_DESC_MAX_CHARS = 120

_OPERATIONAL_WORD_RE = re.compile(
    r"\b(?:never|always|must|required|require|requires|forbidden|prohibited|"
    r"do\s+not|don't|avoid|only|cannot|can't|warning|caution|important|"
    r"strictly|exact|exactly|verbatim|preserve|keep|unless|except|note:|"
    r"default|defaults|fallback|timeout|limit|error|errors|exception|fail|fails|"
    r"failure|invalid|jangan|wajib|harus|tidak\s+boleh|hanya|kecuali|"
    r"tanpa\s+izin|penting|peringatan|catatan:|gagal|galat)\b",
    re.IGNORECASE,
)
_OUTCOME_SENT_RE = re.compile(
    r"^(?:return|returns|raise|raises|throw|throws|fail|fails|yield|yields|"
    r"emit|emits|respond|responds|kembalikan)\b",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r"\b(?:never|do\s+not|don't|cannot|can't|forbidden|prohibited|avoid|"
    r"jangan|tidak\s+boleh|tanpa\s+izin)\b",
    re.IGNORECASE,
)
_REQUIRED_RE = re.compile(
    r"\b(?:must|always|required|strictly|exact|exactly|verbatim|wajib|harus)\b",
    re.IGNORECASE,
)
_NUMERIC_BOUND_RE = re.compile(
    r"(?:<=|>=|!=|==)\s*-?\d+(?:\.\d+)?|\b\d+\.\.\d+\b|[<>]\s*-?\d+(?:\.\d+)?"
)
_BACKTICK_SPAN_RE = re.compile(r"`[^`\n]+`")
_FENCED_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_DOUBLE_QUOTE_LIT_RE = re.compile(r'"[^"\n]{1,160}"')
_SINGLE_QUOTE_LIT_RE = re.compile(r"(?<!\w)'[^'\n]{1,120}'(?!\w)")
_MULTI_SPACE_QUOTE_RE = re.compile(r'"[^"\n]*[ \t]{2,}[^"\n]*"|\'[^\'\n]*[ \t]{2,}[^\'\n]*\'')
_PATH_OR_REGEX_RE = re.compile(r"\\[sdwSDWbBnt]|\\\{|[A-Za-z]:\\|\^\[|\(\?:")
_SEQUENTIAL_RE = re.compile(
    r"\b(?:first|then|next|after|before|step\s+\d+|finally|urutan|pertama|lalu|kemudian)\b",
    re.IGNORECASE,
)
_IMPERATIVE_REPEAT_RE = re.compile(
    r"^(?:increase|increment|decrease|decrement|call|invoke|retry|repeat|"
    r"wait|push|pop|append|send|do\s+not|don't|never|jangan)\b",
    re.IGNORECASE,
)
_PURE_EXAMPLE_SENT_RE = re.compile(
    r"^(?:examples?|for example|e\.g\.,?)\s*:",
    re.IGNORECASE,
)
_LIST_LINE_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+\.)[ \t]+", re.MULTILINE)
_ABBREV_RE = re.compile(r"\b(?:e\.g|i\.e|vs|etc|approx|min|max)\.", re.IGNORECASE)
_REPEAT_PHRASE_RE = re.compile(
    r"\b([A-Za-z0-9_-]+(?:\s+[A-Za-z0-9_-]+){0,3})(?:\s+\1){2,}\b"
)
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`\"'\x00])")
_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "into", "your",
    "only", "when", "will", "never", "always", "must", "dont", "cannot",
    "cant", "avoid", "also", "more", "than", "each", "file", "files",
    "yang", "dari", "atau", "untuk", "dengan", "akan", "tidak", "boleh",
    "jangan", "tanpa", "pada", "dalam", "saat",
})


def _norm_ident(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _is_operational_text(text: str) -> bool:
    if not text:
        return False
    return bool(
        _OPERATIONAL_WORD_RE.search(text)
        or _NUMERIC_BOUND_RE.search(text)
        or _BACKTICK_SPAN_RE.search(text)
        or _FENCED_BLOCK_RE.search(text)
        or _PATH_OR_REGEX_RE.search(text)
        or _MULTI_SPACE_QUOTE_RE.search(text)
    )


def _protect_literals(text: str) -> tuple[str, list[str]]:
    """Replace code blocks, inline code, and quoted literals with opaque placeholders."""
    saved: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        idx = len(saved)
        saved.append(match.group(0))
        return f"\x00FB{idx}\x00"

    out = _FENCED_BLOCK_RE.sub(_stash, text)
    out = _BACKTICK_SPAN_RE.sub(_stash, out)
    out = _DOUBLE_QUOTE_LIT_RE.sub(_stash, out)
    out = _SINGLE_QUOTE_LIT_RE.sub(_stash, out)
    return out, saved


def _restore_literals(text: str, saved: list[str]) -> str:
    if not saved:
        return text
    return re.sub(r"\x00FB(\d+)\x00", lambda m: saved[int(m.group(1))], text)


def _normalize_prose_whitespace(text: str, *, multiline_has_structure: bool) -> str:
    """Collapse redundant whitespace outside protected code/quotes/indentation."""
    lines = text.split("\n")
    out_lines: list[str] = []
    for line in lines:
        if "\x00FB" in line and re.fullmatch(r"\x00FB\d+\x00", line.strip()) is not None:
            out_lines.append(line.rstrip())
            continue
        stripped_right = line.rstrip(" \t\r")
        if not stripped_right:
            out_lines.append("")
            continue
        lead_len = len(stripped_right) - len(stripped_right.lstrip(" \t"))
        lead = stripped_right[:lead_len] if multiline_has_structure else ""
        body = re.sub(r"[ \t]{2,}", " ", stripped_right[lead_len:])
        out_lines.append(lead + body)
    if multiline_has_structure:
        joined = "\n".join(out_lines)
        return re.sub(r"\n{3,}", "\n\n", joined).strip()
    return " ".join(part for part in out_lines if part).strip()


def _collapse_consecutive_repeats(sentences: list[str]) -> list[str]:
    """Remove adjacent duplicate sentences and repeated multi-sentence boilerplate cycles."""
    if len(sentences) <= 1:
        return sentences
    # Pass 1: collapse consecutive repeating cycles of length 2..4 (e.g. [A, B, A, B] -> [A, B])
    cur = list(sentences)
    for cycle_len in (4, 3, 2):
        changed = True
        while changed and len(cur) >= cycle_len * 2:
            changed = False
            rebuilt: list[str] = []
            i = 0
            while i < len(cur):
                if i + cycle_len * 2 <= len(cur) and cur[i : i + cycle_len] == cur[i + cycle_len : i + cycle_len * 2]:
                    block = cur[i : i + cycle_len]
                    rebuilt.extend(block)
                    i += cycle_len
                    while i + cycle_len <= len(cur) and cur[i : i + cycle_len] == block:
                        i += cycle_len
                    changed = True
                else:
                    rebuilt.append(cur[i])
                    i += 1
            cur = rebuilt

    # Pass 2: collapse consecutive single-sentence duplicates safely
    out: list[str] = []
    i = 0
    while i < len(cur):
        j = i + 1
        while j < len(cur) and cur[j] == cur[i]:
            j += 1
        run_len = j - i
        sent = cur[i]
        is_imperative = bool(_IMPERATIVE_REPEAT_RE.match(sent))
        is_sequential = bool(_SEQUENTIAL_RE.search(sent))
        has_strong_neg = bool(_NEGATION_RE.search(sent))
        if run_len >= 2 and not is_imperative and not is_sequential:
            out.append(sent)
        elif run_len >= 3 and not has_strong_neg:
            out.append(sent)
        else:
            out.extend(cur[i:j])
        i = j
    return out


def _norm_bound(token: str) -> str:
    return re.sub(r"\s+", "", token)


def _content_words(text: str) -> set[str]:
    words = {
        w.lower()
        for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", text)
        if w.lower() not in _STOPWORDS
    }
    return words


def is_safe_tool_desc_summary(original: str, summary: str, max_chars: int) -> bool:
    """Validate that a cached/LLM tool description summary preserves operational constraints."""
    orig = (original or "").strip()
    cand = " ".join((summary or "").split()).strip()
    if not orig or not cand:
        return False
    if len(cand) < 8 or len(cand) > max_chars or len(cand) >= len(orig):
        return False
    # Never let an LLM replace fenced code blocks or exact multi-space quoted literals.
    if _FENCED_BLOCK_RE.search(orig) or _MULTI_SPACE_QUOTE_RE.search(orig):
        return False
    # Backticked identifiers/literals must survive verbatim.
    for span in _BACKTICK_SPAN_RE.findall(orig):
        if span not in cand and span.strip("`") not in cand:
            return False
    # Numeric bounds/ranges must survive verbatim (whitespace-insensitive).
    cand_norm_bounds = re.sub(r"\s+", "", cand)
    for bnd in _NUMERIC_BOUND_RE.findall(orig):
        if _norm_bound(bnd) not in cand_norm_bounds:
            return False
    # Negations/prohibitions must keep a negation marker and key content words.
    if _NEGATION_RE.search(orig):
        if not _NEGATION_RE.search(cand):
            return False
        cand_words = _content_words(cand)
        for sent in _SENT_SPLIT_RE.split(orig):
            if _NEGATION_RE.search(sent):
                req_words = _content_words(sent)
                if req_words:
                    overlap = len(req_words & cand_words) / len(req_words)
                    if overlap < 0.5:
                        return False
    # Required/exact markers must survive.
    if _REQUIRED_RE.search(orig) and not _REQUIRED_RE.search(cand):
        return False
    return True


def tool_desc_cache_key(tool_name: str, description: str, max_chars: int) -> str:
    """Stable cache key for a tool's top-level description at a given char budget."""
    collapsed = " ".join((description or "").split())
    raw = f"{tool_name}\0{int(max_chars)}\0{collapsed}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:24]


class ToolDescCache:
    """Persistent LRU-bounded cache of LLM-summarized tool descriptions."""

    def __init__(self, path: Path | None = None, *, max_entries: int = 2048) -> None:
        self.path = path
        self.max_entries = max(64, int(max_entries))
        self._entries: OrderedDict[str, str] = OrderedDict()
        if path is not None and path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                items = data.get("entries", data) if isinstance(data, dict) else {}
                if isinstance(items, dict):
                    for k, v in items.items():
                        if isinstance(k, str) and isinstance(v, str) and v.strip():
                            self._entries[k] = v.strip()
                    while len(self._entries) > self.max_entries:
                        self._entries.popitem(last=False)
            except Exception:
                pass

    def snapshot(self) -> dict[str, str]:
        return dict(self._entries)

    def get(self, key: str) -> str | None:
        val = self._entries.get(key)
        if val is not None:
            self._entries.move_to_end(key)
        return val

    def put_many(self, updates: dict[str, str]) -> int:
        added = 0
        for k, v in updates.items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            cleaned = " ".join(v.split()).strip()
            if not cleaned:
                continue
            self._entries[k] = cleaned
            self._entries.move_to_end(k)
            added += 1
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        if added and self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps({"entries": dict(self._entries)}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                tmp.replace(self.path)
            except Exception:
                pass
        return added


def _split_sentences_safe(text: str) -> list[str]:
    """Split prose into complete sentences without breaking abbreviations."""
    sentinel = "\x00DOT\x00"
    protected = _ABBREV_RE.sub(lambda m: m.group(0)[:-1] + sentinel, text)
    parts = [p.strip() for p in _SENT_SPLIT_RE.split(protected) if p.strip()]
    return [p.replace(sentinel, ".") for p in parts]


def _condense_schema_description(
    text: str,
    max_chars: int,
    *,
    tool_name: str = "",
    tool_desc_cache: dict[str, str] | None = None,
    missing_collector: list[dict[str, Any]] | None = None,
) -> str:
    """Compact tool/parameter descriptions maximally while preserving operational contracts.

    Protects code blocks, inline code, quoted literals, paths, regexes, bullets,
    numeric bounds, and EN/ID safety/obligation directives. Never hard-cuts a
    sentence mid-rule. Validated LLM cache summaries are used only when local
    deterministic compaction still exceeds ``max_chars``.
    """
    if not text:
        return text
    has_code_block = bool(_FENCED_BLOCK_RE.search(text))
    has_list = bool(_LIST_LINE_RE.search(text))
    has_struct_newlines = has_code_block or has_list or bool(_PATH_OR_REGEX_RE.search(text) and "\n" in text)

    protected, saved = _protect_literals(text)
    normalized = _normalize_prose_whitespace(protected, multiline_has_structure=has_struct_newlines)
    if not has_struct_newlines:
        normalized = _REPEAT_PHRASE_RE.sub(r"\1", normalized)
        sentences = _split_sentences_safe(normalized)
        sentences = _collapse_consecutive_repeats(sentences)
        # Drop pure illustrative example sentences that carry no constraints.
        pruned_examples: list[str] = []
        for idx, sent in enumerate(sentences):
            restored_sent = _restore_literals(sent, saved)
            if idx > 0 and _PURE_EXAMPLE_SENT_RE.match(restored_sent) and not _is_operational_text(restored_sent):
                continue
            pruned_examples.append(sent)
        if pruned_examples:
            sentences = pruned_examples
        normalized = " ".join(sentences)
    else:
        sentences = []

    if len(_restore_literals(normalized, saved)) <= max_chars:
        restored = _restore_literals(normalized, saved)
        return restored if len(restored) < len(text) else text

    # Sentence-level selection (single-paragraph prose only).
    candidate_str = normalized
    if not has_struct_newlines:
        # Still over budget: keep lead sentence + ALL operational sentences +
        # as many optional sentences as fit within max_chars (preserving order).
        joined_all = " ".join(sentences)
        if len(_restore_literals(joined_all, saved)) > max_chars and len(sentences) > 1:
            keep_flags = [False] * len(sentences)
            keep_flags[0] = True
            for idx in range(1, len(sentences)):
                restored_sent = _restore_literals(sentences[idx], saved)
                if (
                    _is_operational_text(restored_sent)
                    or _SEQUENTIAL_RE.search(restored_sent)
                    or _IMPERATIVE_REPEAT_RE.match(restored_sent)
                    or (len(restored_sent) <= 48 and _OUTCOME_SENT_RE.match(restored_sent))
                ):
                    keep_flags[idx] = True
            base_len = len(_restore_literals(" ".join(s for s, k in zip(sentences, keep_flags) if k), saved))
            for idx in range(1, len(sentences)):
                if keep_flags[idx]:
                    continue
                extra = 1 + len(_restore_literals(sentences[idx], saved))
                if base_len + extra <= max_chars:
                    keep_flags[idx] = True
                    base_len += extra
            candidate_str = " ".join(s for s, k in zip(sentences, keep_flags) if k)
        else:
            candidate_str = joined_all

    restored = _restore_literals(candidate_str, saved)
    best = restored if len(restored) < len(text) else text

    # If still over budget and eligible, consult validated LLM summary cache (never overwrite
    # code blocks or exact multi-space literal contracts).
    if len(best) > max_chars and tool_name and not has_code_block and not _MULTI_SPACE_QUOTE_RE.search(text):
        key = tool_desc_cache_key(tool_name, text, max_chars)
        if tool_desc_cache is not None:
            cached = tool_desc_cache.get(key)
            if isinstance(cached, str) and is_safe_tool_desc_summary(best, cached, max_chars):
                return cached.strip()
        if missing_collector is not None:
            missing_collector.append(
                {
                    "key": key,
                    "name": tool_name,
                    "description": best,
                    "max_chars": max_chars,
                }
            )
    return best


def _minify_json_schema(
    node: Any,
    *,
    max_desc_chars: int,
    inside_properties: bool = False,
    property_name: str | None = None,
    tool_name: str = "",
) -> Any:
    """Walk schema positions only; drop safe metadata and compact descriptions conservatively.

    Preserves validation keywords, literal values (default/const/enum/x-*), refs,
    and operational $comment guidance. Drops $schema, redundant titles, non-operational
    $comment, and redundant examples while scaling parameter descriptions safely.
    """
    if not isinstance(node, dict):
        return copy.deepcopy(node)
    maps = {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
    singles = {"items", "additionalItems", "additionalProperties", "contains", "not",
               "if", "then", "else", "propertyNames", "unevaluatedProperties", "unevaluatedItems"}
    arrays = {"allOf", "anyOf", "oneOf", "prefixItems"}
    param_desc_limit = max(48, min(max_desc_chars, max(120, max_desc_chars // 2)))
    has_closed_value = "enum" in node or "const" in node
    has_format_hint = "pattern" in node or "format" in node
    norm_prop = _norm_ident(property_name) if property_name is not None else ""
    norm_tool = _norm_ident(tool_name) if tool_name else ""
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in _DROP_SCHEMA_KEYS:
            continue
        if key == "$comment" and isinstance(value, str) and not _is_operational_text(value):
            continue
        if key == "title" and isinstance(value, str):
            norm_title = _norm_ident(value)
            if norm_prop and norm_title == norm_prop:
                continue
            if norm_tool and (norm_title == norm_tool or (node.get("type") == "object" and value.strip().lower() in _GENERIC_SCHEMA_TITLES)):
                continue
        if key == "examples" and isinstance(value, list):
            if has_closed_value:
                continue
            if has_format_hint and value:
                out[key] = copy.deepcopy(value[:1])
                continue
            continue
        if key == "description" and isinstance(value, str):
            condensed = _condense_schema_description(value, param_desc_limit if property_name is not None or inside_properties else max_desc_chars)
            if condensed:
                out[key] = condensed
        elif key in maps and isinstance(value, dict):
            out[key] = {
                name: _minify_json_schema(
                    child,
                    max_desc_chars=max_desc_chars,
                    inside_properties=(key == "properties"),
                    property_name=name if key == "properties" else None,
                ) for name, child in value.items()
            }
        elif key in singles:
            out[key] = [
                _minify_json_schema(child, max_desc_chars=max_desc_chars) for child in value
            ] if isinstance(value, list) else _minify_json_schema(value, max_desc_chars=max_desc_chars)
        elif key in arrays and isinstance(value, list):
            out[key] = [_minify_json_schema(child, max_desc_chars=max_desc_chars) for child in value]
        elif key == "dependencies" and isinstance(value, dict):
            out[key] = {
                name: _minify_json_schema(child, max_desc_chars=max_desc_chars)
                if isinstance(child, dict) else copy.deepcopy(child)
                for name, child in value.items()
            }
        else:
            out[key] = copy.deepcopy(value)
    return out


def minify_tool_declarations(
    wrapper: dict[str, Any],
    *,
    max_desc_chars: int = DEFAULT_TOOL_DESC_MAX_CHARS,
    tool_desc_cache: dict[str, str] | None = None,
    missing_collector: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compact tool documentation and schema metadata while preserving operational contracts.

    Drops redundant schema metadata ($schema, normalized-matching titles, redundant
    examples, non-operational $comment), deduplicates repeated prose, and uses
    constraint-preserving sentence selection. Consults validated tool_desc_cache
    entries only when local compaction still exceeds ``max_desc_chars``. Only
    commits a declaration if its serialized payload shrinks.
    """
    if not isinstance(wrapper, dict):
        return {"minified": False, "tools_minified": 0, "chars_removed": 0, "est_tokens_removed": 0}
    tools = wrapper.get("tools")
    if not isinstance(tools, list):
        return {"minified": False, "tools_minified": 0, "chars_removed": 0, "est_tokens_removed": 0}

    limit = max(40, int(max_desc_chars))
    tools_minified = 0
    chars_removed = 0

    for entry in tools:
        if not isinstance(entry, dict):
            continue
        fdecls = entry.get("functionDeclarations")
        if not isinstance(fdecls, list):
            continue
        for idx, decl in enumerate(fdecls):
            if not isinstance(decl, dict):
                continue
            before_len = len(json.dumps(decl, ensure_ascii=False, separators=(",", ":")))
            new_decl = dict(decl)
            decl_name = str(decl.get("name") or "").strip()
            if isinstance(decl.get("description"), str):
                new_decl["description"] = _condense_schema_description(
                    decl["description"],
                    limit,
                    tool_name=decl_name,
                    tool_desc_cache=tool_desc_cache,
                    missing_collector=missing_collector,
                )
            for schema_key in ("parameters", "parametersJsonSchema"):
                if isinstance(decl.get(schema_key), dict):
                    new_decl[schema_key] = _minify_json_schema(
                        decl[schema_key],
                        max_desc_chars=limit,
                        inside_properties=False,
                        tool_name=decl_name,
                    )
            after_len = len(json.dumps(new_decl, ensure_ascii=False, separators=(",", ":")))
            if after_len < before_len:
                fdecls[idx] = new_decl
                tools_minified += 1
                chars_removed += before_len - after_len

    return {
        "minified": tools_minified > 0,
        "tools_minified": tools_minified,
        "chars_removed": chars_removed,
        "est_tokens_removed": chars_removed // 4,
    }


def strip_prompt_components(
    wrapper: dict[str, Any],
    contents: list[Any] | None = None,
    *,
    disabled_ids: set[str] | list[str] | tuple[str, ...] = (),
    minify_tool_schemas: bool = False,
    tool_desc_max_chars: int = DEFAULT_TOOL_DESC_MAX_CHARS,
    compact_manifests: bool = False,
    tool_desc_cache: dict[str, str] | None = None,
    missing_tool_descs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Strip disabled tools/blocks and optionally minify active tool schemas or manifests in-place.

    Returns metadata describing what was removed and how many characters were saved.
    """
    disabled = {str(x).strip() for x in disabled_ids if isinstance(x, str) and x.strip()}
    if (not disabled and not minify_tool_schemas and not compact_manifests) or not isinstance(wrapper, dict):
        return {
            "stripped": False,
            "stripped_ids": [],
            "minified_tools": 0,
            "compacted_manifests": 0,
            "chars_removed": 0,
            "est_tokens_removed": 0,
        }

    stripped_ids: list[str] = []
    compacted_ids: list[str] = []
    chars_removed = 0

    # 1. Strip tools and synchronize toolConfig.functionCallingConfig.allowedFunctionNames
    tools = wrapper.get("tools")
    removed_tool_names: set[str] = set()
    if isinstance(tools, list):
        new_tools: list[Any] = []
        for entry in tools:
            if not isinstance(entry, dict):
                new_tools.append(entry)
                continue
            fdecls = entry.get("functionDeclarations")
            if isinstance(fdecls, list):
                kept_decls: list[Any] = []
                for decl in fdecls:
                    if not isinstance(decl, dict):
                        kept_decls.append(decl)
                        continue
                    name = str(decl.get("name") or "").strip()
                    cid = f"tool:{name}"
                    if name and cid in disabled:
                        chars_removed += len(json.dumps(decl, ensure_ascii=False, separators=(",", ":")))
                        removed_tool_names.add(name)
                        if cid not in stripped_ids:
                            stripped_ids.append(cid)
                    else:
                        kept_decls.append(decl)
                if kept_decls:
                    updated_entry = dict(entry)
                    updated_entry["functionDeclarations"] = kept_decls
                    new_tools.append(updated_entry)
                elif len(entry) > 1:
                    updated_entry = {k: v for k, v in entry.items() if k != "functionDeclarations"}
                    new_tools.append(updated_entry)
            else:
                kept_entry: dict[str, Any] = {}
                for k, v in entry.items():
                    cid = f"tool_entry:{k}"
                    if cid in disabled:
                        chars_removed += len(json.dumps({str(k): v}, ensure_ascii=False, separators=(",", ":")))
                        if cid not in stripped_ids:
                            stripped_ids.append(cid)
                    else:
                        kept_entry[k] = v
                if kept_entry:
                    new_tools.append(kept_entry)

        if new_tools:
            wrapper["tools"] = new_tools
        else:
            wrapper.pop("tools", None)

    if removed_tool_names and isinstance(wrapper.get("toolConfig"), dict):
        tc = wrapper["toolConfig"]
        fcc = tc.get("functionCallingConfig")
        if isinstance(fcc, dict) and isinstance(fcc.get("allowedFunctionNames"), list):
            kept_names = [n for n in fcc["allowedFunctionNames"] if n not in removed_tool_names]
            if kept_names:
                fcc["allowedFunctionNames"] = kept_names
            else:
                fcc.pop("allowedFunctionNames", None)
                if str(fcc.get("mode") or "").upper() == "ANY":
                    fcc["mode"] = "AUTO"
        if "tools" not in wrapper:
            wrapper.pop("toolConfig", None)

    # 2. Strip systemInstruction XML blocks and sub-items
    si = wrapper.get("systemInstruction")
    if isinstance(si, dict) and isinstance(si.get("parts"), list):
        kept_parts: list[Any] = []
        for part in si["parts"]:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                orig = part["text"]
                new_text = _strip_text_components(
                    orig,
                    disabled,
                    require_known_tags=False,
                    stripped_ids=stripped_ids,
                    compact_manifests=compact_manifests,
                    compacted_ids=compacted_ids,
                ).strip()
                if len(new_text) < len(orig):
                    chars_removed += max(0, len(orig) - len(new_text))
                if new_text:
                    updated_part = dict(part)
                    updated_part["text"] = new_text
                    kept_parts.append(updated_part)
            else:
                kept_parts.append(part)
        if kept_parts:
            si["parts"] = kept_parts
        else:
            wrapper.pop("systemInstruction", None)

    # 3. Strip tagged static blocks if Antigravity or Codex placed them in leading contents
    for _, msg in _iter_leading_context_contents(contents):
        cparts = msg.get("parts")
        if isinstance(cparts, list):
            new_cparts: list[Any] = []
            for part in cparts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    orig = part["text"]
                    new_text = _strip_text_components(
                        orig,
                        disabled,
                        require_known_tags=True,
                        stripped_ids=stripped_ids,
                        compact_manifests=compact_manifests,
                        compacted_ids=compacted_ids,
                    )
                    if len(new_text) < len(orig):
                        chars_removed += max(0, len(orig) - len(new_text))
                    if new_text.strip() or len(cparts) == 1:
                        updated_part = dict(part)
                        updated_part["text"] = new_text.strip() if new_text != orig else orig
                        new_cparts.append(updated_part)
                else:
                    new_cparts.append(part)
            if new_cparts:
                msg["parts"] = new_cparts

    minified_tools = 0
    if minify_tool_schemas:
        min_res = minify_tool_declarations(
            wrapper,
            max_desc_chars=tool_desc_max_chars,
            tool_desc_cache=tool_desc_cache,
            missing_collector=missing_tool_descs,
        )
        minified_tools = int(min_res["tools_minified"])
        chars_removed += int(min_res["chars_removed"])

    compacted_manifests = len(compacted_ids)
    return {
        "stripped": bool(stripped_ids or minified_tools > 0 or compacted_manifests > 0),
        "stripped_ids": stripped_ids,
        "minified_tools": minified_tools,
        "compacted_manifests": compacted_manifests,
        "chars_removed": chars_removed,
        "est_tokens_removed": chars_removed // 4,
    }


def load_prompt_catalog(
    mitm_dir: Path,
    *,
    filename: str = PROMPT_CATALOG_FILENAME,
) -> dict[str, Any]:
    """Load persisted prompt component catalog from ``mitm_dir/<filename>``."""
    path = mitm_dir / filename
    if not path.is_file():
        return {
            "updated_at": "",
            "model": "",
            "raw_sys_hash": "",
            "raw_tools_hash": "",
            "eff_sys_hash": "",
            "eff_tools_hash": "",
            "total_raw_chars": 0,
            "total_raw_est_tokens": 0,
            "total_eff_chars": 0,
            "total_eff_est_tokens": 0,
            "counts": {},
            "components": [],
            "cache_diffs": [],
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("components"), list):
            if not isinstance(data.get("cache_diffs"), list):
                data["cache_diffs"] = []
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {
        "updated_at": "",
        "model": "",
        "raw_sys_hash": "",
        "raw_tools_hash": "",
        "eff_sys_hash": "",
        "eff_tools_hash": "",
        "total_raw_chars": 0,
        "total_raw_est_tokens": 0,
        "total_eff_chars": 0,
        "total_eff_est_tokens": 0,
        "counts": {},
        "components": [],
        "cache_diffs": [],
    }


def load_codex_prompt_catalog(mitm_dir: Path) -> dict[str, Any]:
    """Load persisted Codex prompt component catalog from ``mitm_dir/codex_prompt_catalog.json``."""
    return load_prompt_catalog(mitm_dir, filename=CODEX_PROMPT_CATALOG_FILENAME)


def catalog_has_structured_components(components: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None) -> bool:
    """Return True when *components* has real agentic structure (tools, rules, skills, MCP,
    subagents, or tagged system blocks) rather than being empty or only ``sys:untagged``.
    """
    for item in components or ():
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "")
        cat = str(item.get("category") or "")
        if cat != "system_block" or (cid and cid != "sys:untagged"):
            return True
    return False


class PromptCatalogStore:
    """In-memory cached catalog & drift tracker persisted atomically to ``prompt_catalog.json``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._last_sig: tuple[Any, ...] | None = None
        self._last_written_mtime_ns: int | None = None
        self._prev_hashes: dict[str, str] = {}
        self._drift_counts: dict[str, int] = {}
        self._last_changed_ts: dict[str, str] = {}
        self._cache_diffs: list[dict[str, Any]] = []
        self._has_structured_catalog: bool = False
        self._load_existing()

    def _disk_catalog_state(self) -> tuple[bool, bool]:
        """Inspect current on-disk catalog (for cross-instance safety): ``(has_any, has_structured)``."""
        if not self.path.is_file():
            return False, False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False, False
        if not isinstance(data, dict):
            return False, False
        comps = data.get("components")
        if not isinstance(comps, list) or not comps:
            return False, False
        return True, catalog_has_structured_components(comps)

    def _load_existing(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        raw_comps = data.get("components") or []
        if isinstance(raw_comps, list):
            self._has_structured_catalog = catalog_has_structured_components(raw_comps)
        for item in raw_comps:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "")
            if not cid:
                continue
            if isinstance(item.get("hash"), str):
                self._prev_hashes[cid] = item["hash"]
            if isinstance(item.get("drift_count"), int) and item["drift_count"] > 0:
                self._drift_counts[cid] = item["drift_count"]
            if isinstance(item.get("last_changed_ts"), str) and item["last_changed_ts"]:
                self._last_changed_ts[cid] = item["last_changed_ts"]
        if isinstance(data.get("cache_diffs"), list):
            self._cache_diffs = [d for d in data["cache_diffs"] if isinstance(d, dict)][-20:]

    def observe(
        self,
        raw_catalog: dict[str, Any],
        *,
        model: str,
        raw_sys_hash: str,
        raw_tools_hash: str,
        eff_sys_hash: str,
        eff_tools_hash: str,
        chars_removed: int,
        disabled_ids: list[str] | tuple[str, ...] | set[str],
        cache_diff: dict[str, Any] | None = None,
    ) -> None:
        """Update drift stats and persist ``prompt_catalog.json`` only when something changes."""
        now_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        drifted = False
        components = raw_catalog.get("components") or []
        incoming_structured = catalog_has_structured_components(components)
        disk_has_any, disk_structured = self._disk_catalog_state()
        if not components and (disk_has_any or self._prev_hashes):
            return
        if not incoming_structured and (self._has_structured_catalog or disk_structured):
            return
        if incoming_structured:
            self._has_structured_catalog = True
        for item in components:
            cid = item["id"]
            cur_hash = item["hash"]
            prev_hash = self._prev_hashes.get(cid)
            if prev_hash is not None and prev_hash != cur_hash:
                self._drift_counts[cid] = self._drift_counts.get(cid, 0) + 1
                self._last_changed_ts[cid] = now_ts
                drifted = True
            self._prev_hashes[cid] = cur_hash
            item["drift_count"] = self._drift_counts.get(cid, 0)
            item["last_changed_ts"] = self._last_changed_ts.get(cid, "")

        has_new_diff = isinstance(cache_diff, dict) and bool(cache_diff)
        if has_new_diff:
            entry = dict(cache_diff)
            entry.setdefault("ts", now_ts)
            self._cache_diffs.append(entry)
            if len(self._cache_diffs) > 20:
                self._cache_diffs = self._cache_diffs[-20:]

        sig = (
            model,
            raw_sys_hash,
            raw_tools_hash,
            eff_sys_hash,
            eff_tools_hash,
            int(chars_removed),
            tuple(sorted(disabled_ids)),
        )
        disk_needs_heal = incoming_structured and not disk_structured
        disk_changed_externally = True
        if self.path.is_file():
            try:
                cur_mtime_ns = self.path.stat().st_mtime_ns
                disk_changed_externally = (
                    self._last_written_mtime_ns is None
                    or cur_mtime_ns != self._last_written_mtime_ns
                )
            except OSError:
                disk_changed_externally = True
        if (
            not drifted
            and not has_new_diff
            and not disk_needs_heal
            and not disk_changed_externally
            and sig == self._last_sig
            and self.path.is_file()
        ):
            return
        self._last_sig = sig

        raw_chars = int(raw_catalog.get("total_raw_chars", 0))
        eff_chars = max(0, raw_chars - max(0, int(chars_removed)))
        payload = {
            "updated_at": now_ts,
            "model": model,
            "raw_sys_hash": raw_sys_hash,
            "raw_tools_hash": raw_tools_hash,
            "eff_sys_hash": eff_sys_hash,
            "eff_tools_hash": eff_tools_hash,
            "total_raw_chars": raw_chars,
            "total_raw_est_tokens": raw_chars // 4,
            "total_eff_chars": eff_chars,
            "total_eff_est_tokens": eff_chars // 4,
            "counts": raw_catalog.get("counts", {}),
            "components": components,
            "cache_diffs": list(self._cache_diffs),
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.parent / f".{self.path.name}.tmp.{os.getpid()}"
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
            try:
                self._last_written_mtime_ns = self.path.stat().st_mtime_ns
            except OSError:
                self._last_written_mtime_ns = None
        except OSError:
            pass


_CONV_ID_RE = re.compile(r"(?im)^[ \t]*Conversation ID:\s*([A-Za-z0-9._-]{8,128})\s*$")
_WORKSPACES_HDR_RE = re.compile(r"(?im)^[ \t]*Active Workspaces:\s*$")
_CMD_CWD_RE = re.compile(r"(?im)^[ \t]*Command Working Directory:[ \t]*([^\r\n]+)$")
_WS_SNAPSHOT_RE = re.compile(r"\[Workspace Snapshot:\s*([^\]\r\n]+)\]")


def _extract_workspaces_ordered(system_texts: list[str]) -> list[str]:
    lines_out: list[str] = []
    seen: set[str] = set()
    for txt in system_texts:
        lines = txt.splitlines()
        for idx, ln in enumerate(lines):
            if _WORKSPACES_HDR_RE.match(ln):
                j = idx + 1
                while j < len(lines):
                    nxt = lines[j].strip()
                    if not nxt.startswith("- "):
                        break
                    val = nxt[2:].strip().strip('"').strip("'")
                    if val and val not in seen:
                        seen.add(val)
                        lines_out.append(val)
                    j += 1
    return lines_out


def _extract_workspaces_signature(system_texts: list[str]) -> list[str]:
    return sorted(_extract_workspaces_ordered(system_texts))


def extract_request_workspace_cwd(
    wrapper: Any,
    contents: list[Any] | None = None,
) -> str | None:
    """Extract the active workspace path declared in the request's system/user metadata.

    Checks ``Command Working Directory:`` first, then the first entry under
    ``Active Workspaces:`` (preserving declared order). Scans ``systemInstruction``
    parts first and leading user/system messages in ``contents`` as fallback (in case
    ``<user_information>`` was relocated). Returns ``None`` if no workspace metadata
    is present in the request.
    """
    texts: list[str] = []
    if isinstance(wrapper, dict):
        texts.extend(p.get("text", "") for p in _extract_system_parts(wrapper))
    if isinstance(contents, list):
        for _idx, msg in _iter_leading_context_contents(contents):
            for p in msg.get("parts") or []:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    texts.append(p["text"])
    if not texts:
        return None
    for txt in texts:
        m = _CMD_CWD_RE.search(txt)
        if m:
            val = m.group(1).strip().strip('"').strip("'")
            if val:
                return val
    ordered = _extract_workspaces_ordered(texts)
    if ordered:
        return ordered[0]
    return None


def extract_workspace_snapshot_name(contents: list[Any] | None) -> str | None:
    """Extract workspace folder name from FrostByte's ``[Workspace Snapshot: <name>]`` header."""
    if not isinstance(contents, list):
        return None
    for msg in contents[:6]:
        if not isinstance(msg, dict):
            continue
        for p in msg.get("parts") or []:
            if isinstance(p, dict) and isinstance(p.get("text"), str):
                m = _WS_SNAPSHOT_RE.search(p["text"])
                if m:
                    name = m.group(1).strip()
                    if name:
                        return name
    return None


def extract_session_pin_key(wrapper: dict[str, Any], contents: list[Any] | None = None) -> str:
    """Derive a stable per-conversation key across IDE restarts."""
    if isinstance(wrapper, dict):
        for part in _extract_system_parts(wrapper):
            m = _CONV_ID_RE.search(part.get("text", ""))
            if m:
                return f"conv:{m.group(1).strip()}"
    if isinstance(contents, list) and contents:
        try:
            first_json = json.dumps(contents[0], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            return "msg0:" + hashlib.sha256(first_json.encode("utf-8")).hexdigest()[:20]
        except (TypeError, ValueError):
            pass
    return ""


def compute_system_structural_fingerprint(
    wrapper: dict[str, Any],
    *,
    strip_sig: Any = None,
) -> dict[str, Any]:
    """Build order-independent structural fingerprint of tools, skills, MCP servers, rules, subagents, workspaces."""
    catalog = inspect_prompt_components(wrapper, [])
    tools: list[list[str]] = []
    skills: list[list[str]] = []
    mcp_servers: list[list[str]] = []
    user_rules: list[list[str]] = []
    subagents: list[list[str]] = []

    for item in catalog.get("components") or []:
        cat = item.get("category")
        cid = str(item.get("id") or "")
        chash = str(item.get("hash") or "")
        if cat in {"builtin_tool", "mcp_tool", "tool_entry"}:
            tools.append([cid, chash])
        elif cat == "skill":
            skills.append([cid, chash])
        elif cat == "mcp_server":
            mcp_servers.append([cid, chash])
        elif cat == "user_rule":
            user_rules.append([cid, chash])
        elif cat == "subagent":
            subagents.append([cid, chash])

    sys_texts = [p.get("text", "") for p in _extract_system_parts(wrapper)]
    groups: dict[str, Any] = {
        "tools": sorted(tools),
        "skills": sorted(skills),
        "mcp_servers": sorted(mcp_servers),
        "user_rules": sorted(user_rules),
        "subagents": sorted(subagents),
        "workspaces": _extract_workspaces_signature(sys_texts),
        "strip": strip_sig if strip_sig is not None else [],
    }
    encoded = json.dumps(groups, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    struct_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]
    return {"struct_hash": struct_hash, "groups": groups}


def _hash_system_instruction(si: Any) -> str:
    encoded = json.dumps(si, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


class PinnedSystemStore:
    """Persist post-strip ``systemInstruction`` per conversation to avoid IDE-restart cache busts.

    If an incoming ``systemInstruction`` differs from the pinned copy only due to
    non-structural drift (block reordering, ``<featured_plugins>`` rotation, transient
    metadata/whitespace), the pinned ``systemInstruction`` is restored verbatim so
    ``sys_hash`` remains byte-identical across quick IDE restarts. Genuine additions,
    removals, or edits to tools, skills, MCP servers, user rules, subagents, workspaces,
    or stripper settings automatically refresh the pin.
    """

    def __init__(self, path: Path | None = None, max_entries: int = 64) -> None:
        self.path = path
        self.max_entries = max(8, int(max_entries))
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        items = raw.get("entries") if isinstance(raw, dict) else None
        if not isinstance(items, dict):
            return
        for k, v in items.items():
            if (
                isinstance(k, str)
                and isinstance(v, dict)
                and isinstance(v.get("system_instruction"), dict)
                and isinstance(v.get("struct_hash"), str)
            ):
                self._entries[k] = v
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.parent / f".{self.path.name}.tmp.{os.getpid()}"
            payload = {"entries": dict(self._entries)}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def reconcile(
        self,
        wrapper: dict[str, Any],
        contents: list[Any] | None = None,
        *,
        strip_sig: Any = None,
        defer_groups: set[str] | tuple[str, ...] | list[str] | None = None,
        session_key: str = "",
    ) -> dict[str, Any]:
        if not isinstance(wrapper, dict) or not isinstance(wrapper.get("systemInstruction"), dict):
            return {"action": "noop", "session_key": "", "sys_hash": "", "prev_sys_hash": "", "changed_groups": []}
        session_key = session_key or extract_session_pin_key(wrapper, contents)
        if not session_key:
            return {"action": "noop", "session_key": "", "sys_hash": "", "prev_sys_hash": "", "changed_groups": []}

        si = wrapper["systemInstruction"]
        cur_sys_hash = _hash_system_instruction(si)
        fp = compute_system_structural_fingerprint(wrapper, strip_sig=strip_sig)
        cur_struct_hash = fp["struct_hash"]
        cur_groups = fp["groups"]

        existing = self._entries.get(session_key)
        if existing is None:
            self._entries[session_key] = {
                "sys_hash": cur_sys_hash,
                "struct_hash": cur_struct_hash,
                "groups": cur_groups,
                "system_instruction": copy.deepcopy(si),
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            self._entries.move_to_end(session_key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            self._save()
            return {
                "action": "pinned",
                "session_key": session_key,
                "sys_hash": cur_sys_hash,
                "prev_sys_hash": "",
                "changed_groups": [],
            }

        self._entries.move_to_end(session_key)
        prev_sys_hash = str(existing.get("sys_hash") or "")
        prev_struct_hash = str(existing.get("struct_hash") or "")
        if cur_sys_hash == prev_sys_hash and cur_struct_hash == prev_struct_hash:
            return {
                "action": "hit",
                "session_key": session_key,
                "sys_hash": cur_sys_hash,
                "prev_sys_hash": prev_sys_hash,
                "changed_groups": [],
            }

        if cur_struct_hash == prev_struct_hash:
            wrapper["systemInstruction"] = copy.deepcopy(existing["system_instruction"])
            return {
                "action": "restored",
                "session_key": session_key,
                "sys_hash": prev_sys_hash,
                "prev_sys_hash": cur_sys_hash,
                "changed_groups": [],
            }

        prev_groups = existing.get("groups") if isinstance(existing.get("groups"), dict) else {}
        changed_groups = [
            g for g in cur_groups.keys() if cur_groups.get(g) != prev_groups.get(g)
        ]
        defer_set = {str(g) for g in (defer_groups or ()) if g}
        if defer_set and changed_groups and set(changed_groups).issubset(defer_set):
            wrapper["systemInstruction"] = copy.deepcopy(existing["system_instruction"])
            return {
                "action": "deferred",
                "session_key": session_key,
                "sys_hash": prev_sys_hash,
                "prev_sys_hash": cur_sys_hash,
                "changed_groups": changed_groups,
            }
        self._entries[session_key] = {
            "sys_hash": cur_sys_hash,
            "struct_hash": cur_struct_hash,
            "groups": cur_groups,
            "system_instruction": copy.deepcopy(si),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self._save()
        return {
            "action": "refreshed",
            "session_key": session_key,
            "sys_hash": cur_sys_hash,
            "prev_sys_hash": prev_sys_hash,
            "changed_groups": changed_groups,
        }


_DYNAMIC_SYS_TAG_RE = re.compile(
    r"(?is)[ \t]*<(ADDITIONAL_METADATA|user_context|ide_state)\b[^>]*>.*?</\1>[ \t]*\n?"
)
_DYNAMIC_SYS_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:The current local time is:|Current local time:|Active Document:|Cursor is on line:).*$"
)


def relocate_dynamic_system_blocks(
    wrapper: dict[str, Any],
    contents: list[Any] | None = None,
    *,
    relocate_to_tail: bool = True,
) -> dict[str, Any]:
    """Strip dynamic IDE metadata tags/lines from ``systemInstruction`` and optionally append to tail user message.

    Keeping volatile timestamps, cursor positions, and active document paths
    out of ``systemInstruction`` prevents ``sys_hash`` churn from
    invalidating the static prefix cache.
    """
    if not isinstance(wrapper, dict):
        return {"relocated": False, "removed_chars": 0, "tags": []}
    si = wrapper.get("systemInstruction")
    if not isinstance(si, dict) or not isinstance(si.get("parts"), list):
        return {"relocated": False, "removed_chars": 0, "tags": []}

    extracted: list[str] = []
    tags_found: list[str] = []
    removed_chars = 0
    new_parts: list[Any] = []

    for part in si["parts"]:
        if not isinstance(part, dict) or not isinstance(part.get("text"), str):
            new_parts.append(part)
            continue
        text = part["text"]
        orig_len = len(text)

        def _capture_tag(m: re.Match[str]) -> str:
            tag_name = m.group(1)
            if tag_name not in tags_found:
                tags_found.append(tag_name)
            blk = m.group(0).strip()
            if blk:
                extracted.append(blk)
            return "\n"

        updated = _DYNAMIC_SYS_TAG_RE.sub(_capture_tag, text)

        def _capture_line(m: re.Match[str]) -> str:
            ln = m.group(0).strip()
            if ln:
                extracted.append(ln)
                if "line:dynamic_meta" not in tags_found:
                    tags_found.append("line:dynamic_meta")
            return ""

        updated = _DYNAMIC_SYS_LINE_RE.sub(_capture_line, updated)
        if updated != text:
            updated = re.sub(r"\n{3,}", "\n\n", updated).strip("\n")
            removed_chars += max(0, orig_len - len(updated))
            if updated or len(si["parts"]) == 1:
                new_parts.append({**part, "text": updated})
        else:
            new_parts.append(part)

    if not extracted:
        return {"relocated": False, "removed_chars": 0, "tags": []}

    if not new_parts:
        new_parts = [{"text": ""}]
    si["parts"] = new_parts

    appended_to_tail = False
    if relocate_to_tail and isinstance(contents, list) and contents:
        last_msg = contents[-1]
        if (
            isinstance(last_msg, dict)
            and last_msg.get("role") == "user"
            and isinstance(last_msg.get("parts"), list)
        ):
            has_text_part = any(isinstance(p, dict) and isinstance(p.get("text"), str) for p in last_msg["parts"])
            if has_text_part:
                joined = "\n".join(extracted).strip()
                existing_tail = "\n".join(
                    p.get("text", "") for p in last_msg["parts"] if isinstance(p, dict) and isinstance(p.get("text"), str)
                )
                if joined and "<frostbyte_dynamic_context>" not in existing_tail and joined not in existing_tail:
                    last_msg["parts"].append(
                        {"text": f"<frostbyte_dynamic_context>\n{joined}\n</frostbyte_dynamic_context>"}
                    )
                    appended_to_tail = True

    return {
        "relocated": True,
        "removed_chars": removed_chars,
        "tags": tags_found,
        "appended_to_tail": appended_to_tail,
    }


def _extract_sys_lines_for_diff(wrapper: dict[str, Any], *, max_lines: int = 500) -> list[str]:
    lines: list[str] = []
    for part in _extract_system_parts(wrapper):
        for raw in part.get("text", "").splitlines():
            s = raw.strip()
            if s:
                lines.append(s[:160])
                if len(lines) >= max_lines:
                    return lines
    return lines


def compute_context_diff(
    prev_snap: dict[str, Any] | None,
    cur_wrapper: dict[str, Any],
    cur_catalog: dict[str, Any],
    *,
    eff_sys_hash: str,
    eff_tools_hash: str,
    model: str = "",
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Compare consecutive effective ``systemInstruction`` + ``tools`` snapshots and emit cache-bust diff."""
    comp_hashes = {
        str(c.get("id") or ""): str(c.get("hash") or "")
        for c in (cur_catalog.get("components") or [])
        if isinstance(c, dict) and c.get("id")
    }
    cur_snap: dict[str, Any] = {
        "sys_hash": eff_sys_hash,
        "tools_hash": eff_tools_hash,
        "comp_hashes": comp_hashes,
        "sys_lines": _extract_sys_lines_for_diff(cur_wrapper),
    }
    if prev_snap is None:
        return cur_snap, None

    sys_changed = prev_snap.get("sys_hash", "") != eff_sys_hash
    tools_changed = prev_snap.get("tools_hash", "") != eff_tools_hash
    if not sys_changed and not tools_changed:
        return cur_snap, None

    prev_comps: dict[str, str] = prev_snap.get("comp_hashes") or {}
    added_ids = sorted(k for k in comp_hashes if k not in prev_comps)
    removed_ids = sorted(k for k in prev_comps if k not in comp_hashes)
    modified_ids = sorted(k for k in comp_hashes if k in prev_comps and prev_comps[k] != comp_hashes[k])

    line_samples: list[str] = []
    if sys_changed:
        prev_lines = set(prev_snap.get("sys_lines") or [])
        cur_lines = set(cur_snap["sys_lines"])
        for ln in cur_snap["sys_lines"]:
            if ln not in prev_lines:
                line_samples.append("+ " + ln[:120])
                if len(line_samples) >= 4:
                    break
        for ln in prev_snap.get("sys_lines") or []:
            if ln not in cur_lines:
                line_samples.append("- " + ln[:120])
                if len(line_samples) >= 8:
                    break

    parts: list[str] = []
    if sys_changed:
        parts.append(f"sys:{prev_snap.get('sys_hash', '')}->{eff_sys_hash}")
    if tools_changed:
        parts.append(f"tools:{prev_snap.get('tools_hash', '')}->{eff_tools_hash}")
    comp_tokens: list[str] = []
    comp_tokens.extend(f"+{cid}" for cid in added_ids[:4])
    comp_tokens.extend(f"-{cid}" for cid in removed_ids[:4])
    comp_tokens.extend(f"~{cid}" for cid in modified_ids[:4])
    if comp_tokens:
        parts.append(" ".join(comp_tokens))

    diff_event = {
        "model": model,
        "sys_changed": sys_changed,
        "tools_changed": tools_changed,
        "prev_sys_hash": prev_snap.get("sys_hash", ""),
        "new_sys_hash": eff_sys_hash,
        "prev_tools_hash": prev_snap.get("tools_hash", ""),
        "new_tools_hash": eff_tools_hash,
        "added_ids": added_ids[:16],
        "removed_ids": removed_ids[:16],
        "modified_ids": modified_ids[:16],
        "sys_line_diff_sample": line_samples,
        "summary": " | ".join(parts) or "hash changed",
    }
    return cur_snap, diff_event
