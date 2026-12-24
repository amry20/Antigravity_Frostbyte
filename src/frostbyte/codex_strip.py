"""Apply Prompt Inspector rules to native Codex request fields."""

from __future__ import annotations

from typing import Any

from .codex_adapter import _extract_tool_decls
from .codex_chain_compactor import is_codex_leading_harness_item
from .prompt_inspector import _strip_text_components

STRICT_BLOCK = "prompt_strip_host_enforcement_unavailable"
MCP_TOOL_DENIED = "prompt_strip_tool_denied"
CODEX_SHELL_TOOL_NAMES = frozenset({"bash", "shell", "exec_command", "shell_command"})


def mcp_tool_rule(name: str, server: str, disabled: set[str]) -> bool:
    return bool(codex_tool_rule(f"mcp__{server}__{name}", disabled))


def codex_tool_rule(name: str, disabled: set[str]) -> set[str]:
    candidates = {f"tool:{name}"}
    if name.lower() in CODEX_SHELL_TOOL_NAMES:
        candidates.update(rule for rule in disabled if rule.lower().removeprefix("tool:") in CODEX_SHELL_TOOL_NAMES
                          and rule.startswith("tool:"))
    if name.startswith("mcp__") and name.count("__") >= 2:
        _, server, tool = name.split("__", 2)
        candidates.add(f"mcp_server:{server}")
        if tool.lower() not in CODEX_SHELL_TOOL_NAMES:
            candidates.add(f"tool:{tool}")
    return candidates & disabled


def strip_codex_payload(body: dict[str, Any], disabled: set[str]) -> set[str]:
    """Rewrite editable fields in place, preserving the wire format and call history."""
    if not disabled:
        return set()
    nested = body.get("response")
    target = nested if body.get("type") == "response.create" and isinstance(nested, dict) and "input" not in body else body
    removed: set[str] = set()

    def mark(*ids: str) -> bool:
        matched = disabled.intersection(ids)
        removed.update(matched)
        return bool(matched)

    def deny_mcp_tool(label: str, name: Any) -> bool:
        matched = codex_tool_rule(f"mcp__{label}__{name}", disabled)
        removed.update(matched)
        return bool(matched)

    def keep_tools(tools: list[Any], namespace: str = "") -> list[Any]:
        kept = []
        for tool in tools:
            if not isinstance(tool, dict):
                kept.append(tool)
                continue
            kind = tool.get("type", "")
            if mark(f"tool_entry:{kind}"):
                continue
            if kind == "namespace" and isinstance(tool.get("tools"), list):
                ns = str(tool.get("name") or "")
                server = ns.removeprefix("mcp__")
                if ns.startswith("mcp__") and mark(f"mcp_server:{server}"):
                    continue
                children = keep_tools(tool["tools"], ns)
                if children == tool["tools"]:
                    kept.append(tool)
                elif children:
                    kept.append({**tool, "tools": children})
                continue
            if kind == "mcp":
                label = str(tool.get("server_label") or tool.get("name") or "mcp")
                catalog_name = label if label.lower().startswith("mcp") else f"mcp_{label}"
                if mark(f"mcp_server:{label}", f"tool:{kind}", f"tool:{catalog_name}"):
                    continue
                # An unrestricted hosted MCP declaration cannot exclude a single tool.
                # Keep it only if its explicit allowlist can express the remaining tools.
                prefix = f"tool:mcp__{label}__"
                allowed = tool.get("allowed_tools")
                names = allowed.get("tool_names") if isinstance(allowed, dict) else allowed
                if isinstance(names, list):
                    remaining = [name for name in names if not deny_mcp_tool(label, name)]
                    if remaining == names:
                        kept.append(tool)
                    elif remaining:
                        kept.append({**tool, "allowed_tools": (
                            {**allowed, "tool_names": remaining} if isinstance(allowed, dict) else remaining
                        )})
                    continue
                if isinstance(tool.get("server_label"), str) and isinstance(tool.get("name"), str):
                    if deny_mcp_tool(label, tool["name"]):
                        continue
                elif mark(*(rule for rule in disabled if rule.startswith(prefix))):
                    continue
            declarations = _extract_tool_decls([tool], namespace=namespace or str(tool.get("namespace") or ""))
            names = [d["name"] for d in declarations] or [str(tool.get("name") or kind)]
            matches = set().union(*(codex_tool_rule(name, disabled) for name in names))
            removed.update(matches)
            if not matches:
                kept.append(tool)
        return kept

    def edit_text(text: str, *, known: bool) -> str:
        ids: list[str] = []
        edited = _strip_text_components(text, disabled, require_known_tags=known, stripped_ids=ids)
        removed.update(ids)
        return edited

    if isinstance(target.get("instructions"), str):
        target["instructions"] = edit_text(target["instructions"], known=False)

    for field in ("input", "messages"):
        items = target.get(field)
        if not isinstance(items, list):
            continue
        leading = True
        updated = []
        for item in items:
            if not isinstance(item, dict):
                leading = False
                updated.append(item)
                continue
            if item.get("type") == "additional_tools" and isinstance(item.get("tools"), list):
                tools = keep_tools(item["tools"])
                if tools == item["tools"]:
                    updated.append(item)
                elif tools:
                    updated.append({**item, "tools": tools})
                continue
            role = item.get("role")
            if role in {"system", "developer"} or (leading and is_codex_leading_harness_item(item)):
                original = item.get("content")
                content = original
                if isinstance(content, str):
                    content = edit_text(content, known=role == "user")
                elif isinstance(content, list):
                    content = [
                        {**part, "text": edit_text(part["text"], known=role == "user")}
                        if isinstance(part, dict) and isinstance(part.get("text"), str) else part
                        for part in content
                    ]
                    if content != original:
                        content = [part for part in content if not isinstance(part, dict) or part.get("text") != ""]
                if content != original:
                    if content:
                        updated.append({**item, "content": content})
                    continue
            else:
                leading = False
            updated.append(item)
        target[field] = updated

    original_tools = target.get("tools")
    if isinstance(original_tools, list):
        target["tools"] = keep_tools(original_tools)
    choice = target.get("tool_choice")
    if isinstance(choice, dict):
        if choice.get("type") == "allowed_tools" and isinstance(choice.get("tools"), list):
            kept = keep_tools(choice["tools"])
            if kept != choice["tools"]:
                target["tool_choice"] = {**choice, "tools": kept} if kept else "none"
        else:
            kept = keep_tools([choice])
            removed_declarations = [t for t in original_tools or [] if t not in target.get("tools", [])]
            if not kept or choice in removed_declarations:
                target["tool_choice"] = "auto" if target.get("tools") else "none"
    elif choice == "required" and original_tools and not target.get("tools"):
        target["tool_choice"] = "none"
    return removed
