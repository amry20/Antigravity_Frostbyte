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
                                        "description": "Search mode.",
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
        self.assertGreater(res["chars_removed"], 80)

        decl = wrapper["tools"][0]["functionDeclarations"][0]
        self.assertEqual(decl["name"], "search_files")
        self.assertLessEqual(len(decl["description"]), 80)
        self.assertNotIn("Examples:", decl["description"])

        params = decl["parameters"]
        self.assertNotIn("$schema", params)
        self.assertEqual(params["required"], ["query"])
        q_prop = params["properties"]["query"]
        self.assertNotIn("title", q_prop)
        self.assertNotIn("examples", q_prop)
        self.assertLessEqual(len(q_prop["description"]), 80)
        # Enum and default must survive minification
        self.assertEqual(params["properties"]["mode"]["enum"], ["fast", "full"])
        self.assertEqual(params["properties"]["mode"]["default"], "fast")

        # Direct call is deterministic and idempotent
        res2 = minify_tool_declarations(wrapper, max_desc_chars=80)
        self.assertFalse(res2["minified"])
        self.assertEqual(res2["chars_removed"], 0)


if __name__ == "__main__":
    unittest.main()
