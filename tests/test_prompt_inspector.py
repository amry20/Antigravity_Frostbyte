"""Tests for static prompt component inspection, stripping, and drift catalog."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import tests._path  # noqa: F401
from frostbyte.prompt_inspector import (
    PROMPT_CATALOG_FILENAME,
    PromptCatalogStore,
    inspect_prompt_components,
    load_prompt_catalog,
    minify_tool_declarations,
    strip_prompt_components,
)

SAMPLE_SYSTEM_TEXT = """<identity>
You are Antigravity, an AI coding assistant.
</identity>
<skills>
Available skills:
- caveman (C:\\skills\\caveman\\SKILL.md): Terse caveman voice for concise answers.
- generative_ui (C:\\skills\\gen_ui\\SKILL.md): Render interactive HTML widgets.
</skills>
<mcp_servers>
```
# codebase-memory-mcp
Lazy:
index_repository
search_graph
# sequential-thinking
# sqz
Lazy:
compress
sqz_read_file
```
</mcp_servers>
<subagents>
Available subagents:
- research: Read-only codebase explorer.
- browser: Chrome DevTools UI automation subagent.
</subagents>
<featured_plugins>
Google Workspace: Docs, Sheets, Slides.
</featured_plugins>
<user_rules>
<RULE[user_global]>
SECRET_RULE_CONTENT_DO_NOT_LEAK
</RULE[user_global]>
</user_rules>
"""


def _sample_wrapper() -> dict:
    return {
        "systemInstruction": {"role": "user", "parts": [{"text": SAMPLE_SYSTEM_TEXT}]},
        "tools": [
            {
                "functionDeclarations": [
                    {"name": "run_command", "description": "Execute a shell command."},
                    {"name": "search_marketplace", "description": "Search Agent Marketplace plugins."},
                    {"name": "mcp_sqz_compress", "description": "Compress output via sqz."},
                ]
            },
            {"googleSearch": {}},
        ],
        "toolConfig": {
            "functionCallingConfig": {
                "mode": "ANY",
                "allowedFunctionNames": ["run_command", "search_marketplace"],
            }
        },
    }


class TestPromptInspector(unittest.TestCase):
    def test_inspect_catalogs_tools_skills_mcp_rules_and_redacts_rule_body(self) -> None:
        wrapper = _sample_wrapper()
        cat = inspect_prompt_components(wrapper)
        by_id = {c["id"]: c for c in cat["components"]}

        self.assertGreater(cat["total_raw_chars"], 500)
        self.assertEqual(by_id["tool:run_command"]["category"], "builtin_tool")
        self.assertEqual(by_id["tool:mcp_sqz_compress"]["category"], "mcp_tool")
        self.assertEqual(by_id["tool_entry:googleSearch"]["category"], "tool_entry")
        self.assertEqual(by_id["sys:featured_plugins"]["category"], "system_block")
        self.assertEqual(by_id["skill:caveman"]["category"], "skill")
        self.assertEqual(by_id["skill:caveman"]["parent"], "sys:skills")
        self.assertEqual(by_id["mcp_server:codebase-memory-mcp"]["description"], "2 lazy tools")
        self.assertEqual(by_id["mcp_server:sequential-thinking"]["description"], "0 tools listed")
        self.assertEqual(by_id["subagent:browser"]["category"], "subagent")
        self.assertEqual(by_id["rule:user_global"]["category"], "user_rule")

        serialized = json.dumps(cat)
        self.assertNotIn("SECRET_RULE_CONTENT_DO_NOT_LEAK", serialized)

    def test_strip_tools_skills_mcp_servers_blocks_and_tool_config(self) -> None:
        wrapper = _sample_wrapper()
        res = strip_prompt_components(
            wrapper,
            disabled_ids=[
                "tool:search_marketplace",
                "tool:run_command",
                "tool_entry:googleSearch",
                "sys:featured_plugins",
                "skill:generative_ui",
                "mcp_server:codebase-memory-mcp",
                "subagent:browser",
                "rule:user_global",
            ],
        )
        self.assertTrue(res["stripped"])
        self.assertGreater(res["chars_removed"], 300)
        self.assertIn("tool:search_marketplace", res["stripped_ids"])
        self.assertIn("sys:featured_plugins", res["stripped_ids"])

        # Only mcp_sqz_compress remains in tools
        remaining_tools = [
            d["name"] for d in wrapper["tools"][0]["functionDeclarations"]
        ]
        self.assertEqual(remaining_tools, ["mcp_sqz_compress"])
        self.assertEqual(len(wrapper["tools"]), 1)

        # allowedFunctionNames emptied -> mode stepped down from ANY to AUTO
        fcc = wrapper["toolConfig"]["functionCallingConfig"]
        self.assertNotIn("allowedFunctionNames", fcc)
        self.assertEqual(fcc["mode"], "AUTO")

        sys_text = wrapper["systemInstruction"]["parts"][0]["text"]
        self.assertIn("<identity>", sys_text)
        self.assertNotIn("<featured_plugins>", sys_text)
        self.assertIn("caveman", sys_text)
        self.assertNotIn("generative_ui", sys_text)
        self.assertNotIn("codebase-memory-mcp", sys_text)
        self.assertIn("# sqz", sys_text)
        self.assertIn("```", sys_text)
        self.assertIn("- research:", sys_text)
        self.assertNotIn("- browser:", sys_text)
        self.assertNotIn("SECRET_RULE_CONTENT_DO_NOT_LEAK", sys_text)

    def test_strip_all_tools_removes_tools_and_tool_config(self) -> None:
        wrapper = _sample_wrapper()
        res = strip_prompt_components(
            wrapper,
            disabled_ids=[
                "tool:run_command",
                "tool:search_marketplace",
                "tool:mcp_sqz_compress",
                "tool_entry:googleSearch",
            ],
        )
        self.assertTrue(res["stripped"])
        self.assertNotIn("tools", wrapper)
        self.assertNotIn("toolConfig", wrapper)

    def test_contents0_normal_user_prompt_is_untouched(self) -> None:
        wrapper = {"systemInstruction": {"parts": [{"text": "<identity>\nHi\n</identity>"}]}}
        contents = [
            {"role": "user", "parts": [{"text": "Explain <custom_xml>foo</custom_xml> in my code."}]},
        ]
        cat = inspect_prompt_components(wrapper, contents)
        ids = {c["id"] for c in cat["components"]}
        self.assertNotIn("sys:custom_xml", ids)

        res = strip_prompt_components(wrapper, contents, disabled_ids=["sys:custom_xml"])
        self.assertFalse(res["stripped"])
        self.assertIn("<custom_xml>foo</custom_xml>", contents[0]["parts"][0]["text"])

    def test_catalog_store_persists_and_tracks_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str)
            store = PromptCatalogStore(mitm_dir / PROMPT_CATALOG_FILENAME)
            w1 = _sample_wrapper()
            c1 = inspect_prompt_components(w1)
            store.observe(
                c1,
                model="gemini-4-hydrogen",
                raw_sys_hash="aaaa1111",
                raw_tools_hash="bbbb2222",
                eff_sys_hash="aaaa1111",
                eff_tools_hash="bbbb2222",
                chars_removed=0,
                disabled_ids=[],
            )
            loaded = load_prompt_catalog(mitm_dir)
            self.assertEqual(loaded["model"], "gemini-4-hydrogen")
            self.assertTrue(all(x["drift_count"] == 0 for x in loaded["components"]))

            # Mutate one tool schema -> drift_count becomes 1 for that tool only
            w2 = _sample_wrapper()
            w2["tools"][0]["functionDeclarations"][1]["description"] = "Updated marketplace catalog!"
            c2 = inspect_prompt_components(w2)
            store.observe(
                c2,
                model="gemini-4-hydrogen",
                raw_sys_hash="aaaa1111",
                raw_tools_hash="cccc3333",
                eff_sys_hash="aaaa1111",
                eff_tools_hash="cccc3333",
                chars_removed=0,
                disabled_ids=[],
            )
            loaded2 = load_prompt_catalog(mitm_dir)
            by_id = {x["id"]: x for x in loaded2["components"]}
            self.assertEqual(by_id["tool:search_marketplace"]["drift_count"], 1)
            self.assertEqual(by_id["tool:run_command"]["drift_count"], 0)

    def test_mcp_servers_with_format_fence_ignores_template_and_strips_last_server(self) -> None:
        text = """<mcp_servers>
Each server follows this format:
```
# <serverName>
Eager:
<toolName>
Lazy:
<toolName>
```
# codebase-memory-mcp
Lazy:
index_repository
# sqz
Lazy:
compress
sqz_read_file
</mcp_servers>"""
        wrapper = {"systemInstruction": {"parts": [{"text": text}]}}
        cat = inspect_prompt_components(wrapper)
        by_id = {c["id"]: c for c in cat["components"]}
        self.assertNotIn("mcp_server:<serverName>", by_id)
        self.assertIn("mcp_server:codebase-memory-mcp", by_id)
        self.assertIn("mcp_server:sqz", by_id)
        self.assertGreater(by_id["mcp_server:sqz"]["chars"], 20)
        self.assertEqual(by_id["mcp_server:sqz"]["description"], "2 lazy tools")

        res = strip_prompt_components(wrapper, disabled_ids=["mcp_server:sqz"])
        self.assertTrue(res["stripped"])
        out_txt = wrapper["systemInstruction"]["parts"][0]["text"]
        self.assertNotIn("# sqz", out_txt)
        self.assertNotIn("sqz_read_file", out_txt)
        self.assertIn("# codebase-memory-mcp", out_txt)
        self.assertIn("# <serverName>", out_txt)

    def test_all_items_including_untagged_are_removable_and_strippable(self) -> None:
        wrapper = _sample_wrapper()
        wrapper["systemInstruction"]["parts"][0]["text"] = (
            "Preamble untagged instructions longer than twenty chars.\n"
            + wrapper["systemInstruction"]["parts"][0]["text"]
        )
        cat = inspect_prompt_components(wrapper)
        self.assertTrue(all(c["removable"] for c in cat["components"]))
        all_ids = [c["id"] for c in cat["components"]]
        self.assertIn("sys:untagged", all_ids)

        res = strip_prompt_components(wrapper, disabled_ids=all_ids)
        self.assertTrue(res["stripped"])
        self.assertNotIn("tools", wrapper)
        self.assertNotIn("toolConfig", wrapper)
        self.assertNotIn("systemInstruction", wrapper)

    def test_strip_only_untagged_keeps_xml_blocks(self) -> None:
        wrapper = {
            "systemInstruction": {
                "parts": [
                    {"text": "Header untagged block longer than twenty chars.\n<identity>\nKeep me\n</identity>\nTail untagged block longer than twenty chars."}
                ]
            }
        }
        res = strip_prompt_components(wrapper, disabled_ids=["sys:untagged"])
        self.assertTrue(res["stripped"])
        self.assertEqual(res["stripped_ids"], ["sys:untagged"])
        out = wrapper["systemInstruction"]["parts"][0]["text"]
        self.assertIn("<identity>\nKeep me\n</identity>", out)
        self.assertNotIn("Header untagged", out)
        self.assertNotIn("Tail untagged", out)

    def test_minify_tool_declarations_preserves_schema_structure(self) -> None:
        wrapper = {
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "search_files",
                            "description": (
                                "Search files across the repository using ripgrep patterns and return matching lines. "
                                "Examples: search_files(query='foo') or search_files(query='bar', path='src')."
                            ),
                            "parameters": {
                                "type": "object",
                                "$schema": "http://json-schema.org/draft-07/schema#",
                                "required": ["query"],
                                "properties": {
                                    "query": {
                                        "type": "string",
                                        "title": "Query",
                                        "description": (
                                            "Exact regex or plain text pattern to match against file contents across the workspace. "
                                            "For example: 'def main' or 'class Config'."
                                        ),
                                        "examples": ["def main"],
                                    },
                                    "mode": {
                                        "type": "string",
                                        "enum": ["fast", "full"],
                                        "default": "fast",
                                        "title": "mode", "description": "Search mode.",
                                    },
                                },
                            },
                        }
                    ]
                }
            ]
        }
        res = strip_prompt_components(wrapper, minify_tool_schemas=True, tool_desc_max_chars=80)
        self.assertTrue(res["stripped"])
        self.assertEqual(res["minified_tools"], 1)
        self.assertGreater(res["chars_removed"], 0)

        decl = wrapper["tools"][0]["functionDeclarations"][0]
        self.assertEqual(decl["name"], "search_files")
        # Pure illustrative prose examples are pruned while keeping the core contract.
        self.assertNotIn("Examples:", decl["description"])
        self.assertEqual(
            decl["description"],
            "Search files across the repository using ripgrep patterns and return matching lines.",
        )

        params = decl["parameters"]
        self.assertNotIn("$schema", params)
        self.assertEqual(params["required"], ["query"])
        q_prop = params["properties"]["query"]
        # Non-redundant title ("Query" for "q" vs "query"): "Query" matches "query" normalized!
        self.assertNotIn("title", q_prop)
        self.assertNotIn("examples", q_prop)
        self.assertNotIn("For example:", q_prop["description"])
        self.assertIn("Exact regex", q_prop["description"])
        # Exact property-name titles can be removed without losing documentation.
        self.assertNotIn("title", params["properties"]["mode"])
        self.assertEqual(params["properties"]["mode"]["enum"], ["fast", "full"])
        self.assertEqual(params["properties"]["mode"]["default"], "fast")

        # Direct call is deterministic and idempotent
        res2 = minify_tool_declarations(wrapper, max_desc_chars=80)
        self.assertFalse(res2["minified"])
        self.assertEqual(res2["chars_removed"], 0)

    def test_minify_tool_declarations_scales_param_desc_limit_with_tool_desc_max_chars(self) -> None:
        long_param_desc = (
            "The exact string to be replaced, including whitespace. "
            "If it appears multiple times in the file, every occurrence is replaced unless narrowed "
            "with surrounding context lines so edits stay surgical and unambiguous."
        )
        wrapper = {
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "edit_file",
                            "description": "Edits an existing file using Target and Replacement strings.",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "Target": {
                                        "type": "string",
                                        "description": long_param_desc,
                                    }
                                },
                            },
                        }
                    ]
                }
            ]
        }
        minify_tool_declarations(wrapper, max_desc_chars=640)
        got = wrapper["tools"][0]["functionDeclarations"][0]["parameters"]["properties"]["Target"]["description"]
        self.assertGreater(len(got), 150)
        self.assertIn("unambiguous", got)

    def test_pinned_system_store_restores_non_structural_drift_and_refreshes_on_skill_or_tool_change(self) -> None:
        from frostbyte.prompt_inspector import PINNED_SYSTEM_FILENAME, PinnedSystemStore

        def _make_wrapper(
            *,
            featured: str = "plugin-a",
            reverse_skills: bool = False,
            extra_skill: bool = False,
            extra_tool: bool = False,
            conv_id: str = "df8b861b-7c47-44ba-8fe3-746d43a5fe40",
        ) -> dict:
            skills = [
                "- caveman (C:/skills/caveman/SKILL.md): Terse voice.",
                "- plugin (C:/skills/plugin/SKILL.md): Manage plugins.",
            ]
            if extra_skill:
                skills.append("- newskill (C:/skills/new/SKILL.md): Brand new skill.")
            if reverse_skills:
                skills.reverse()
            sys_text = (
                "<skills>\nAvailable skills:\n" + "\n".join(skills) + "\n</skills>\n"
                f"<featured_plugins>\nExample: {featured}\n</featured_plugins>\n"
                "<mcp_servers>\n# codebase-memory-mcp\nEager:\nLazy:\nsearch_graph\n</mcp_servers>\n"
                "<user_rules>\n<RULE[user_global]>\n- Be terse.\n</RULE[user_global]>\n</user_rules>\n"
                "<user_information>\nActive Workspaces:\n- d:\\Super RTK\n"
                f"Conversation ID: {conv_id}\n</user_information>"
            )
            fdecls = [{"name": "read_file", "description": "Read file"}]
            if extra_tool:
                fdecls.append({"name": "mcp_extra_tool", "description": "New MCP tool"})
            return {
                "systemInstruction": {"parts": [{"text": sys_text}]},
                "tools": [{"functionDeclarations": fdecls}],
            }

        with tempfile.TemporaryDirectory() as tmp_str:
            store_path = Path(tmp_str) / PINNED_SYSTEM_FILENAME
            store1 = PinnedSystemStore(store_path)

            w1 = _make_wrapper(featured="plugin-a")
            orig_si = w1["systemInstruction"]["parts"][0]["text"]
            r1 = store1.reconcile(w1, [{"role": "user", "parts": [{"text": "hello"}]}], strip_sig=[[], False, False, 120])
            self.assertEqual(r1["action"], "pinned")
            self.assertEqual(r1["session_key"], "conv:df8b861b-7c47-44ba-8fe3-746d43a5fe40")

            # After IDE + proxy restart: featured_plugins rotated and skills order reversed,
            # but no real skill/tool/rule/workspace change -> must restore exact pinned systemInstruction!
            store2 = PinnedSystemStore(store_path)
            w2 = _make_wrapper(featured="plugin-b-rotated", reverse_skills=True)
            r2 = store2.reconcile(w2, [{"role": "user", "parts": [{"text": "hello"}]}], strip_sig=[[], False, False, 120])
            self.assertEqual(r2["action"], "restored")
            self.assertEqual(r2["sys_hash"], r1["sys_hash"])
            self.assertEqual(w2["systemInstruction"]["parts"][0]["text"], orig_si)

            # User adds a skill -> must refresh pin!
            w3 = _make_wrapper(featured="plugin-b-rotated", extra_skill=True)
            r3 = store2.reconcile(w3, [{"role": "user", "parts": [{"text": "hello"}]}], strip_sig=[[], False, False, 120])
            self.assertEqual(r3["action"], "refreshed")
            self.assertIn("skills", r3["changed_groups"])
            self.assertIn("newskill", w3["systemInstruction"]["parts"][0]["text"])

            # User adds a tool -> must refresh pin!
            w4 = _make_wrapper(featured="plugin-b-rotated", extra_skill=True, extra_tool=True)
            r4 = store2.reconcile(w4, [{"role": "user", "parts": [{"text": "hello"}]}], strip_sig=[[], False, False, 120])
            self.assertEqual(r4["action"], "refreshed")
            self.assertIn("tools", r4["changed_groups"])

    def test_pinned_system_store_falls_back_to_msg0_hash_when_no_conv_id(self) -> None:
        from frostbyte.prompt_inspector import PinnedSystemStore

        store = PinnedSystemStore(None)
        w1 = {"systemInstruction": {"parts": [{"text": "<identity>A</identity>"}]}}
        c1 = [{"role": "user", "parts": [{"text": "Initial prompt"}]}]
        r1 = store.reconcile(w1, c1)
        self.assertEqual(r1["action"], "pinned")
        self.assertTrue(r1["session_key"].startswith("msg0:"))

    def test_pinned_system_store_defers_user_rules_drift_when_requested(self) -> None:
        from frostbyte.prompt_inspector import PinnedSystemStore

        def _make_wrapper(rule_body: str, *, extra_tool: bool = False) -> dict:
            sys_text = (
                "<user_rules>\n<RULE[user_global]>\n" + rule_body + "\n</RULE[user_global]>\n</user_rules>\n"
                "<user_information>\nActive Workspaces:\n- d:\\Super RTK\n"
                "Conversation ID: 49b219fd-d7eb-4aca-a470-ec5707b44e55\n</user_information>"
            )
            fdecls = [{"name": "read_file", "description": "Read file"}]
            if extra_tool:
                fdecls.append({"name": "write_file", "description": "Write file"})
            return {
                "systemInstruction": {"parts": [{"text": sys_text}]},
                "tools": [{"functionDeclarations": fdecls}],
            }

        store = PinnedSystemStore(None)
        w1 = _make_wrapper("- Rule v1.")
        orig_si = w1["systemInstruction"]["parts"][0]["text"]
        r1 = store.reconcile(w1, [{"role": "user", "parts": [{"text": "hi"}]}])
        self.assertEqual(r1["action"], "pinned")

        # Mid-session user_rules edit with defer_groups -> must restore pinned systemInstruction!
        w2 = _make_wrapper("- Rule v2 edited on disk.")
        r2 = store.reconcile(
            w2,
            [{"role": "user", "parts": [{"text": "hi"}]}],
            defer_groups=("user_rules", "skills", "subagents"),
        )
        self.assertEqual(r2["action"], "deferred")
        self.assertEqual(r2["changed_groups"], ["user_rules"])
        self.assertEqual(r2["sys_hash"], r1["sys_hash"])
        self.assertEqual(w2["systemInstruction"]["parts"][0]["text"], orig_si)

        # Tool change is NOT in defer_groups -> must refresh immediately
        w3 = _make_wrapper("- Rule v2 edited on disk.", extra_tool=True)
        r3 = store.reconcile(
            w3,
            [{"role": "user", "parts": [{"text": "hi"}]}],
            defer_groups=("user_rules", "skills", "subagents"),
        )
        self.assertEqual(r3["action"], "refreshed")
        self.assertIn("tools", r3["changed_groups"])
        self.assertIn("Rule v2", w3["systemInstruction"]["parts"][0]["text"])

        # Without defer_groups (e.g. cold cache after TTL) -> user_rules refreshes cleanly
        w4 = _make_wrapper("- Rule v3 after TTL.", extra_tool=True)
        r4 = store.reconcile(
            w4,
            [{"role": "user", "parts": [{"text": "hi"}]}],
            defer_groups=(),
        )
        self.assertEqual(r4["action"], "refreshed")
        self.assertEqual(r4["changed_groups"], ["user_rules"])
        self.assertIn("Rule v3", w4["systemInstruction"]["parts"][0]["text"])

    def test_relocate_dynamic_system_blocks_moves_volatile_meta_to_tail(self) -> None:
        from frostbyte.mitm_telemetry import hash_context_parts
        from frostbyte.prompt_inspector import relocate_dynamic_system_blocks

        def _make_dynamic_wrapper(ts: str, doc: str, line_no: int) -> tuple[dict, list]:
            si_text = (
                "<identity>\nYou are Antigravity.\n</identity>\n"
                "<user_rules>\nKeep terse.\n</user_rules>\n"
                "<featured_plugins>\n- Canva\n</featured_plugins>\n"
                "<ADDITIONAL_METADATA>\n"
                f"The current local time is: {ts}\n"
                f"Active Document: {doc}\n"
                f"Cursor is on line: {line_no}\n"
                "</ADDITIONAL_METADATA>\n"
            )
            contents = [{"role": "user", "parts": [{"text": "Explain this file"}]}]
            return {"systemInstruction": {"parts": [{"text": si_text}]}, "contents": contents}, contents

        w1, c1 = _make_dynamic_wrapper("2026-12-03T19:00:00Z", "src/a.py", 10)
        w2, c2 = _make_dynamic_wrapper("2026-12-03T19:05:00Z", "src/b.py", 42)
        res1 = relocate_dynamic_system_blocks(w1, c1)
        res2 = relocate_dynamic_system_blocks(w2, c2)

        self.assertTrue(res1["relocated"])
        self.assertTrue(res1["appended_to_tail"])
        self.assertEqual(hash_context_parts(w1)["sys_hash"], hash_context_parts(w2)["sys_hash"])
        self.assertNotIn("ADDITIONAL_METADATA", w1["systemInstruction"]["parts"][0]["text"])
        self.assertIn("<featured_plugins>", w1["systemInstruction"]["parts"][0]["text"])
        self.assertNotIn("featured_plugins", res1["tags"])
        self.assertIn("<identity>", w1["systemInstruction"]["parts"][0]["text"])
        self.assertIn("Active Document: src/b.py", c2[0]["parts"][-1]["text"])
        self.assertIn("<frostbyte_dynamic_context>", c2[0]["parts"][-1]["text"])

    def test_relocate_dynamic_system_blocks_no_tail_preserves_featured_plugins(self) -> None:
        from frostbyte.prompt_inspector import relocate_dynamic_system_blocks

        w = {
            "systemInstruction": {
                "parts": [
                    {
                        "text": (
                            "<identity>\nYou are Antigravity.\n</identity>\n"
                            "<featured_plugins>\n- Canva\n</featured_plugins>\n"
                            "<ADDITIONAL_METADATA>\nActive Document: src/a.py\n</ADDITIONAL_METADATA>\n"
                        )
                    }
                ]
            },
            "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
        }
        res = relocate_dynamic_system_blocks(w, w["contents"], relocate_to_tail=False)
        self.assertTrue(res["relocated"])
        self.assertFalse(res["appended_to_tail"])
        self.assertEqual(res["tags"], ["ADDITIONAL_METADATA"])
        self.assertEqual(len(w["contents"][0]["parts"]), 1)
        self.assertNotIn("<frostbyte_dynamic_context>", w["contents"][0]["parts"][0]["text"])
        self.assertIn("<featured_plugins>", w["systemInstruction"]["parts"][0]["text"])

    def test_compute_context_diff_and_catalog_store_records_cache_diffs(self) -> None:
        from frostbyte.mitm_telemetry import hash_context_parts
        from frostbyte.prompt_inspector import (
            PromptCatalogStore,
            compute_context_diff,
            inspect_prompt_components,
            load_prompt_catalog,
        )

        def _make_ctx_wrapper(*, extra_skill: bool = False, extra_tool: bool = False) -> dict:
            skill_extra = "\n- newskill (C:/s/newskill/SKILL.md): Extra skill." if extra_skill else ""
            tools = [{"name": "read_file", "description": "Read a file"}]
            if extra_tool:
                tools.append({"name": "extra_tool", "description": "Extra tool"})
            return {
                "systemInstruction": {
                    "parts": [
                        {
                            "text": (
                                "<identity>\nAntigravity\n</identity>\n"
                                "<skills>\nAvailable skills:\n"
                                "- caveman (C:/s/caveman/SKILL.md): Terse."
                                + skill_extra
                                + "\n</skills>\n"
                            )
                        }
                    ]
                },
                "tools": [{"functionDeclarations": tools}],
            }

        w1 = _make_ctx_wrapper()
        w2 = _make_ctx_wrapper(extra_skill=True, extra_tool=True)
        cat1 = inspect_prompt_components(w1, [])
        cat2 = inspect_prompt_components(w2, [])
        p1 = hash_context_parts(w1)
        p2 = hash_context_parts(w2)

        snap1, diff1 = compute_context_diff(
            None, w1, cat1, eff_sys_hash=p1["sys_hash"], eff_tools_hash=p1["tools_hash"], model="gemini-4"
        )
        self.assertIsNone(diff1)
        snap2, diff2 = compute_context_diff(
            snap1, w2, cat2, eff_sys_hash=p2["sys_hash"], eff_tools_hash=p2["tools_hash"], model="gemini-4"
        )
        self.assertIsNotNone(diff2)
        assert diff2 is not None
        self.assertTrue(diff2["sys_changed"])
        self.assertTrue(diff2["tools_changed"])
        self.assertIn("skill:newskill", diff2["added_ids"])
        self.assertIn("tool:extra_tool", diff2["added_ids"])
        self.assertTrue(diff2["sys_line_diff_sample"])

        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp)
            store = PromptCatalogStore(mitm_dir / "prompt_catalog.json")
            store.observe(
                cat2,
                model="gemini-4",
                raw_sys_hash=p2["sys_hash"],
                raw_tools_hash=p2["tools_hash"],
                eff_sys_hash=p2["sys_hash"],
                eff_tools_hash=p2["tools_hash"],
                chars_removed=0,
                disabled_ids=[],
                cache_diff=diff2,
            )
            loaded = load_prompt_catalog(mitm_dir)
            self.assertEqual(len(loaded["cache_diffs"]), 1)
            self.assertEqual(loaded["cache_diffs"][0]["new_tools_hash"], p2["tools_hash"])

    def test_tool_desc_cache_rejects_lossy_and_accepts_safe_summary(self) -> None:
        from frostbyte.prompt_inspector import (
            ToolDescCache,
            is_safe_tool_desc_summary,
            tool_desc_cache_key,
        )

        description = (
            "Search the repository graph for functions, classes, and routes. "
            "Must use regex syntax in `name_pattern` and keep limit <= 50. "
            "Never query outside the active workspace. "
            "Examples: search_graph(name_pattern='.*Handler.*')."
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache = ToolDescCache(Path(tmp) / "tool_desc_cache.json")
            key = tool_desc_cache_key("search_graph", description, 140)
            # Lossy summary dropping constraints MUST be rejected.
            cache.put_many({key: "Search graph."})
            wrapper = {"tools": [{"functionDeclarations": [
                {"name": "search_graph", "description": description}
            ]}]}
            missing: list[dict] = []
            minify_tool_declarations(
                wrapper,
                max_desc_chars=140,
                tool_desc_cache=cache.snapshot(),
                missing_collector=missing,
            )
            out_desc = wrapper["tools"][0]["functionDeclarations"][0]["description"]
            self.assertIn("Must use regex syntax", out_desc)
            self.assertIn("Never query outside", out_desc)
            self.assertNotIn("Examples:", out_desc)
            self.assertEqual(len(missing), 1)

            # Safe summary preserving all constraints IS accepted.
            safe_summary = "Search graph; must use regex in `name_pattern`, limit <= 50; never query outside workspace."
            self.assertTrue(is_safe_tool_desc_summary(out_desc, safe_summary, 140))
            cache.put_many({key: safe_summary})
            wrapper2 = {"tools": [{"functionDeclarations": [
                {"name": "search_graph", "description": description}
            ]}]}
            minify_tool_declarations(
                wrapper2,
                max_desc_chars=140,
                tool_desc_cache=cache.snapshot(),
            )
            self.assertEqual(wrapper2["tools"][0]["functionDeclarations"][0]["description"], safe_summary)

    def test_mitm_pipeline_tool_llm_summary_validates_constraints_before_caching(self) -> None:
        import io
        from unittest import mock
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp:
            pipe = MitmPipeline(mitm_dir=Path(tmp))
            pipe.model_condense_enabled = True
            args = dict(
                upstream_url="https://provider.invalid/generateContent",
                headers={"Authorization": "Bearer test"},
                wrapper_template=None,
            )
            unsafe_item = {
                "key": "unsafe",
                "name": "run_command",
                "max_chars": 80,
                "description": "Run shell commands in workspace. Never expose credentials or secrets.",
            }
            safe_item = {
                "key": "safe",
                "name": "run_command",
                "max_chars": 80,
                "description": "Run shell commands in the active workspace cleanly. Never expose credentials or secrets.",
            }
            fake_payload = {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": json.dumps({
                                "unsafe": "Run commands.",
                                "safe": "Run shell commands; never expose credentials or secrets.",
                            })
                        }]
                    }
                }]
            }

            class _FakeResp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            fake_opener = mock.Mock()
            fake_opener.open.return_value = _FakeResp(json.dumps(fake_payload).encode("utf-8"))
            with mock.patch("urllib.request.build_opener", return_value=fake_opener):
                saved = pipe._try_llm_summarize_tool_descs(batch=[unsafe_item, safe_item], **args)
            self.assertNotIn("unsafe", saved)
            self.assertIn("safe", saved)
            self.assertIsNone(pipe.tool_desc_cache.get("unsafe"))
            self.assertEqual(pipe.tool_desc_cache.get("safe"), saved["safe"])

    def test_compact_manifests_compacts_subagents_and_strips_disabled(self) -> None:
        verbose_subagents = (
            "<subagents>\n"
            "## Invoking Subagents\n"
            + ("Long verbose boilerplate explaining invoke_subagent and send_message rules. " * 12)
            + "\nAvailable subagents:\n"
            "- self: Inherit parent agent config.\n"
            "- research: Read-only codebase explorer. " + ("Extra redundant guidance. " * 20) + "\n"
            "- browser: Chrome DevTools UI automation subagent. " + ("Never probe localhost with curl. " * 40) + "\n"
            "</subagents>"
        )
        wrapper = {"systemInstruction": {"role": "user", "parts": [{"text": verbose_subagents}]}}
        sres = strip_prompt_components(
            wrapper,
            disabled_ids=["subagent:self"],
            compact_manifests=True,
        )
        self.assertTrue(sres["stripped"])
        self.assertGreaterEqual(sres["compacted_manifests"], 1)
        self.assertIn("subagent:self", sres["stripped_ids"])
        out = wrapper["systemInstruction"]["parts"][0]["text"]
        self.assertIn("- research: Read-only codebase explorer.", out)
        self.assertIn("- browser: Chrome DevTools UI automation subagent.", out)
        self.assertNotIn("- self:", out)
        self.assertNotIn("Never probe localhost with curl.", out)
        self.assertLess(len(out), 400)

    def test_prompt_catalog_store_preserves_rich_catalog_against_untagged_and_cross_instance_wipes(self) -> None:
        from frostbyte.prompt_inspector import PromptCatalogStore, load_prompt_catalog

        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp)
            cat_path = mitm_dir / "prompt_catalog.json"
            store_main = PromptCatalogStore(cat_path)
            rich_wrapper = {
                "tools": [{"functionDeclarations": [{"name": "run_command", "description": "Run shell command"}]}],
                "systemInstruction": {"role": "user", "parts": [{"text": SAMPLE_SYSTEM_TEXT}]},
            }
            rich_cat = inspect_prompt_components(rich_wrapper, [])
            self.assertGreater(len(rich_cat["components"]), 3)
            store_main.observe(
                rich_cat,
                model="gemini-4-hydrogen-tiered-high",
                raw_sys_hash="sys_rich",
                raw_tools_hash="tools_rich",
                eff_sys_hash="sys_rich",
                eff_tools_hash="tools_rich",
                chars_removed=0,
                disabled_ids=[],
            )
            saved_before = load_prompt_catalog(mitm_dir)
            orig_count = len(saved_before["components"])
            self.assertGreater(orig_count, 3)

            # Separate store instance (like BYOMRequestOptimizer vs MitmPipeline) observing a trivial
            # untagged helper prompt ("You are a helpful coding assistant.") MUST NOT wipe rich catalog.
            store_other = PromptCatalogStore(cat_path)
            trivial_wrapper = {
                "systemInstruction": {"role": "user", "parts": [{"text": "You are a helpful coding assistant."}]}
            }
            trivial_cat = inspect_prompt_components(trivial_wrapper, [])
            self.assertEqual([c["id"] for c in trivial_cat["components"]], ["sys:untagged"])
            store_other.observe(
                trivial_cat,
                model="byom/chatgpt/gpt-6-luna",
                raw_sys_hash="sys_triv",
                raw_tools_hash="tools_empty",
                eff_sys_hash="sys_triv",
                eff_tools_hash="tools_empty",
                chars_removed=0,
                disabled_ids=[],
            )
            # Also an empty catalog observation on the same store must not wipe it
            store_main.observe(
                inspect_prompt_components({}, []),
                model="gemini-4-hydrogen-tiered-high",
                raw_sys_hash="empty",
                raw_tools_hash="empty",
                eff_sys_hash="empty",
                eff_tools_hash="empty",
                chars_removed=0,
                disabled_ids=[],
            )
            saved_after = load_prompt_catalog(mitm_dir)
            self.assertEqual(len(saved_after["components"]), orig_count)
            self.assertEqual(saved_after["model"], "gemini-4-hydrogen-tiered-high")
            self.assertIn("tool:run_command", {c["id"] for c in saved_after["components"]})

    def test_byom_optimizer_helper_turn_does_not_overwrite_prompt_catalog(self) -> None:
        from frostbyte.byom.config import BYOMModelConfig, BYOMProviderConfig
        from frostbyte.byom.optimizer import BYOMRequestOptimizer
        from frostbyte.byom.router import ResolvedTarget
        from frostbyte.prompt_inspector import PromptCatalogStore, load_prompt_catalog

        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp)
            cat_path = mitm_dir / "prompt_catalog.json"
            # Pre-seed rich main IDE catalog (as written by MitmPipeline)
            rich_wrapper = {
                "tools": [{"functionDeclarations": [{"name": "fb_read_slices", "description": "Read slices"}]}],
                "systemInstruction": {"role": "user", "parts": [{"text": SAMPLE_SYSTEM_TEXT}]},
            }
            PromptCatalogStore(cat_path).observe(
                inspect_prompt_components(rich_wrapper, []),
                model="gemini-4-hydrogen-tiered-high",
                raw_sys_hash="sys_main",
                raw_tools_hash="tools_main",
                eff_sys_hash="sys_main",
                eff_tools_hash="tools_main",
                chars_removed=0,
                disabled_ids=[],
            )
            before = load_prompt_catalog(mitm_dir)
            self.assertIn("tool:fb_read_slices", {c["id"] for c in before["components"]})

            opt = BYOMRequestOptimizer(mitm_dir=mitm_dir)
            mdl = BYOMModelConfig(id="gpt-6-luna", reasoning=True, default_thinking_level="high")
            prov = BYOMProviderConfig(
                id="chatgpt",
                name="ChatGPT",
                dialect="openai-responses",
                base_url="https://chatgpt.com/backend-api/codex",
                auth_mode="chatgpt-codex",
                models=[mdl],
            )
            target = ResolvedTarget(provider=prov, model=mdl, effort="high")

            # Helper call (e.g. Head-Shot / Prompt Polish with X-FrostByte-Helper: 1) even with tags must NOT overwrite
            helper_req = {
                "systemInstruction": {"role": "user", "parts": [{"text": "<identity>Head-Shot router</identity>"}]},
                "contents": [{"role": "user", "parts": [{"text": "route prompt"}]}],
            }
            opt.optimize(helper_req, target=target, is_helper=True)
            after_helper = load_prompt_catalog(mitm_dir)
            self.assertEqual(after_helper["model"], "gemini-4-hydrogen-tiered-high")
            self.assertIn("tool:fb_read_slices", {c["id"] for c in after_helper["components"]})

            # Non-helper main BYOM agentic turn with tools MUST update catalog
            main_byom_req = {
                "tools": [{"functionDeclarations": [{"name": "fb_apply_edits", "description": "Apply edits"}]}],
                "systemInstruction": {"role": "user", "parts": [{"text": SAMPLE_SYSTEM_TEXT}]},
                "contents": [{"role": "user", "parts": [{"text": "fix bug"}]}],
            }
            opt.optimize(main_byom_req, target=target, is_helper=False)
            after_main = load_prompt_catalog(mitm_dir)
            self.assertEqual(after_main["model"], "byom/chatgpt/gpt-6-luna")
            self.assertIn("tool:fb_apply_edits", {c["id"] for c in after_main["components"]})

    def test_prompt_catalog_store_heals_stale_disk_even_when_sig_unchanged(self) -> None:
        from frostbyte.prompt_inspector import PromptCatalogStore, load_prompt_catalog

        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp)
            cat_path = mitm_dir / "prompt_catalog.json"
            store = PromptCatalogStore(cat_path)
            rich_wrapper = {
                "tools": [{"functionDeclarations": [{"name": "run_command", "description": "Run shell command"}]}],
                "systemInstruction": {"role": "user", "parts": [{"text": SAMPLE_SYSTEM_TEXT}]},
            }
            rich_cat = inspect_prompt_components(rich_wrapper, [])
            store.observe(
                rich_cat,
                model="gemini-4-neon-high",
                raw_sys_hash="sys_rich",
                raw_tools_hash="tools_rich",
                eff_sys_hash="sys_rich",
                eff_tools_hash="tools_rich",
                chars_removed=0,
                disabled_ids=[],
            )
            # Simulate an older/external writer replacing prompt_catalog.json with a trivial untagged helper catalog
            stale_payload = {
                "updated_at": "2027-01-01T14:19:52Z",
                "model": "byom/chatgpt/gpt-6-luna",
                "components": [{"id": "sys:untagged", "category": "system_block", "hash": "abc"}],
            }
            cat_path.write_text(json.dumps(stale_payload), encoding="utf-8")
            # Next observation with the EXACT same sig must heal disk back to the structured catalog
            store.observe(
                inspect_prompt_components(rich_wrapper, []),
                model="gemini-4-neon-high",
                raw_sys_hash="sys_rich",
                raw_tools_hash="tools_rich",
                eff_sys_hash="sys_rich",
                eff_tools_hash="tools_rich",
                chars_removed=0,
                disabled_ids=[],
            )
            healed = load_prompt_catalog(mitm_dir)
            self.assertEqual(healed["model"], "gemini-4-neon-high")
            self.assertIn("tool:run_command", {c["id"] for c in healed["components"]})


if __name__ == "__main__":
    unittest.main()
