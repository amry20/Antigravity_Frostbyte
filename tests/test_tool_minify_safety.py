"""Offline contract and payload regressions for conservative tool minification."""
from copy import deepcopy
import json

import pytest

from frostbyte.prompt_inspector import minify_tool_declarations, tool_desc_cache_key


def compact(description, *, schema=None, limit=80, **kwargs):
    decl = {"name": "probe", "description": description}
    if schema is not None:
        decl["parameters"] = schema
    wrapper = {"tools": [{"functionDeclarations": [decl]}]}
    result = minify_tool_declarations(wrapper, max_desc_chars=limit, **kwargs)
    return wrapper["tools"][0]["functionDeclarations"][0], result


@pytest.mark.parametrize("description", [
    "Read a file and return its contents with useful contextual information for repository inspection. Never read credentials or private keys.",
    'Match the literal string "A  B" exactly; two spaces are required.',
    "Run a command. Always set WaitMsBeforeAsync 500..10000 and toolSummary. Avoid interactive commands.",
    "Use `A  B` exactly. Example:\n```python\nif x:\n    pass\n```\nNever change indentation.",
    "One choice only:\n- append: retain existing data\n- overwrite: replace all data",
    "Simpan berkas. Jangan ubah kredensial atau hapus isi tanpa izin.",
    "Use regex \\s{2} and path C:\\data\\file.txt; preserve newlines.\nNever delete source files.",
    "Call in order. First read state. Then update state. Then read state.",
    "Increase the counter. Increase the counter. Return its value.",
    "Do not retry. Do not retry. Return an error.",
])
def test_unknown_or_operational_descriptions_remain_exact(description):
    out, _ = compact(description, limit=40)
    assert out["description"] == description


def test_illustrative_example_dropped_while_rules_preserved():
    description = "Edit a file using exact string replacement. Examples: replace foo with bar. Never edit outside the workspace."
    out, result = compact(description, limit=40)
    assert "exact string replacement" in out["description"]
    assert "Never edit outside the workspace." in out["description"]
    assert "Examples:" not in out["description"]
    assert result["chars_removed"] > 0


def test_no_lossy_cache_and_cycle_dedup_shrinks_without_helper_queue():
    description = "Read file contents. Never expose secrets. " * 5
    key = tool_desc_cache_key("probe", description, 80)
    missing = []
    out, result = compact(description, tool_desc_cache={key: "Read files."}, missing_collector=missing)
    assert out["description"] == "Read file contents. Never expose secrets."
    assert missing == []
    assert result["chars_removed"] > 100


def test_repeated_plain_documentation_shrinks_without_hard_cut():
    sentence = "Reads a file from disk with full metadata and detailed documentation."
    out, result = compact((sentence + " ") * 8, limit=40)
    assert out["description"] == sentence
    assert len(out["description"]) > 40  # Soft target, no ellipsis or incomplete sentence.
    assert result["chars_removed"] > 400


def test_literals_extensions_keywords_and_named_properties_survive():
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://example.invalid/contract", "$comment": "Keep this guidance.",
        "type": "object", "required": ["title", "description", "examples"],
        "additionalProperties": False,
        "properties": {
            "title": {"type": "string"},
            "description": {"type": "string"},
            "examples": {"type": "array", "items": {"type": "string"}},
            "payload": {
                "type": "object", "default": {"description": "A  B", "examples": [1], "title": "payload"},
                "const": {"title": "payload", "description": "D  E"},
                "enum": [{"title": "payload", "examples": [2]}],
                "examples": [{"title": "payload", "description": "F  G"}],
                "x-extension": {"title": "payload", "examples": [3], "description": "H  I"},
            },
        },
        "$defs": {"Thing": {"type": ["string", "null"], "minLength": 2}},
        "allOf": [{"if": {"required": ["title"]}, "then": {"required": ["description"]}}],
        "dependentRequired": {"description": ["title"]},
    }
    original = deepcopy(schema)
    expected = deepcopy(schema)
    expected.pop("$schema")
    expected["properties"]["payload"].pop("examples")
    out, _ = compact("Keep every schema constraint.", schema=schema)
    assert out["parameters"] == expected
    assert schema == original


@pytest.mark.parametrize("branch", [
    "items", "additionalProperties", "contains", "not", "if", "then", "else",
    "propertyNames", "unevaluatedProperties", "unevaluatedItems", "additionalItems",
])
def test_schema_single_positions_preserve_contract(branch):
    child = {"type": "object", "properties": {"name": {"type": "string", "title": "name"}},
             "required": ["name"], "additionalProperties": False}
    out, _ = compact("A contract.", schema={branch: child})
    actual = out["parameters"][branch]
    assert "title" not in actual["properties"]["name"]
    assert actual["required"] == ["name"]
    assert actual["additionalProperties"] is False
    assert child["properties"]["name"]["title"] == "name"


@pytest.mark.parametrize("branch", ["allOf", "anyOf", "oneOf", "prefixItems", "items"])
def test_schema_array_positions_compact_only_redundant_titles(branch):
    out, _ = compact("A contract.", schema={branch: [
        {"type": "object", "properties": {"q": {"title": "q", "type": "string"}}}, False,
    ]})
    assert out["parameters"][branch][0]["properties"]["q"] == {"type": "string"}
    assert out["parameters"][branch][1] is False


def test_distinct_titles_and_ref_targets_preserved():
    schema = {"properties": {"q": {"title": "Regex search pattern", "$ref": "#/$defs/S"}},
              "$defs": {"S": {"title": "S", "type": "string", "pattern": "^[A-Z]+$"}}}
    out, _ = compact("A contract.", schema=schema)
    assert out["parameters"] == schema


def test_normalized_redundant_titles_and_pattern_examples():
    schema = {
        "title": "ProbeTool",
        "properties": {
            "file_path": {"title": "File Path", "type": "string"},
            "code": {"type": "string", "pattern": "^[A-Z]+$", "examples": ["ABC", "XYZ"]},
            "mode": {"type": "string", "enum": ["a", "b"], "examples": ["a"]},
        },
        "$comment": "Generated automatically by schema exporter",
    }
    out, _ = compact("A contract.", schema=schema, limit=80)
    params = out["parameters"]
    assert "title" not in params["properties"]["file_path"]
    assert params["properties"]["code"]["examples"] == ["ABC"]
    assert "examples" not in params["properties"]["mode"]
    assert "$comment" not in params


def test_idempotence_non_growth_and_parameter_schema_alias():
    wrapper = {"tools": [{"functionDeclarations": [{
        "name": "read_file", "description": "Reads a file from disk. " * 30,
        "parametersJsonSchema": {"type": "object", "properties": {
            "path": {"title": "path", "type": "string", "description": "Use an absolute path. Never read secrets."},
        }, "required": ["path"]},
    }]}]}
    before = len(json.dumps(wrapper, separators=(",", ":")))
    first = minify_tool_declarations(wrapper, max_desc_chars=40)
    saved = deepcopy(wrapper)
    second = minify_tool_declarations(wrapper, max_desc_chars=40)
    after = len(json.dumps(wrapper, separators=(",", ":")))
    assert after < before
    assert first["chars_removed"] == before - after
    assert wrapper == saved
    assert not second["minified"]
    assert wrapper["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"]["required"] == ["path"]
