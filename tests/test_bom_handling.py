"""Regression coverage for UTF-8 BOMs in source parsing and edits."""
from codecs import BOM_UTF8
from pathlib import Path

import pytest

from frostbyte.composite_tools import _check_edited_syntax, apply_edits
from frostbyte.dev_tools import _build_py_file_context
from frostbyte.edit_guards import (
    ReadTracker,
    _python_function_spans,
    check_python_local_imports,
    check_python_members_and_kwargs,
)
from frostbyte.ponytail_tools import _extract_python_public_sigs
from frostbyte.serena_tools import _check_syntax_basic, _extract_python_docstrings, replace_in_files
from frostbyte.skeleton import _skeleton_python
from frostbyte.smart_router import _compact_symbol_outline, _py_symbol_span
from frostbyte.symbol_editor import edit_symbol


BOM = "\ufeff"
FIRST = b"def first():\r\n    return 1\r\n"
SECOND = b"def second():\r\n    return 2\r\n"


@pytest.fixture
def bom_file(tmp_path: Path) -> Path:
    path = tmp_path / "fixture.py"
    path.write_bytes(BOM_UTF8 + FIRST + b"\r\n" + SECOND)
    return path


def test_edit_symbol_preserves_bom_and_crlf(bom_file: Path, tmp_path: Path) -> None:
    index_dir = tmp_path / "index"
    rc, message, *_ = edit_symbol(bom_file, "second", target="return 2", replacement="return 20", index_dir=index_dir)
    assert rc == 0, message
    second = SECOND.replace(b"return 2", b"return 20")
    assert bom_file.read_bytes() == BOM_UTF8 + FIRST + b"\r\n" + second

    rc, message, *_ = edit_symbol(
        bom_file, "first", content="def first():\n    return 10\n", index_dir=index_dir, show_diff=True,
    )
    assert rc == 0, message
    assert "-    return 1\n+    return 10" in message
    assert BOM not in message
    expected = BOM_UTF8 + FIRST.replace(b"return 1", b"return 10") + b"\r\n" + second
    assert bom_file.read_bytes() == expected

    rc, message, *_ = edit_symbol(bom_file, "second", content="def second(:", index_dir=index_dir)
    assert rc == 1 and "syntax error" in message
    assert bom_file.read_bytes() == expected


@pytest.mark.parametrize("check", [_check_edited_syntax, _check_syntax_basic])
@pytest.mark.parametrize(
    ("filename", "valid", "invalid"),
    [("module.py", "value = 1\n", "value = (\n"), ("data.json", '{"value": 1}', '{"value": }')],
)
def test_syntax_guard_ignores_only_one_leading_bom(check, filename, valid, invalid) -> None:
    path = Path(filename)
    assert check(path, valid) is None
    assert check(path, BOM + valid) is None
    assert check(path, BOM + invalid) is not None
    assert check(path, BOM + BOM + valid) is not None
    assert check(path, " " + BOM + valid) is not None


def test_apply_edits_rejects_new_syntax_error_on_bom_file(bom_file: Path) -> None:
    original = bom_file.read_bytes()
    result = apply_edits([{"path": str(bom_file), "target": "return 2", "replacement": "return ("}])
    assert result["applied"] == 0
    assert "Syntax validation failed" in result["error"]
    assert bom_file.read_bytes() == original


@pytest.mark.parametrize(
    ("edit", "body"),
    [
        ({"symbol": "first", "position": "before", "replacement": "import os"}, b"import os\r\n" + FIRST),
        ({"symbol": "first", "replacement": "def first():\n    return 10"}, FIRST.replace(b"1", b"10")),
        ({"symbol": "first", "position": "delete"}, b""),
        ({"start_line": 1, "end_line": 2, "replacement": "value = 10"}, b"value = 10\r\n"),
    ],
)
def test_apply_edits_preserves_bom_at_start(bom_file: Path, edit, body) -> None:
    result = apply_edits([{"path": str(bom_file), **edit}])
    assert result["applied"] == 1, result.get("error")
    updated = bom_file.read_bytes()
    assert updated == BOM_UTF8 + body + b"\r\n" + SECOND
    assert _check_edited_syntax(bom_file, updated.decode("utf-8")) is None


@pytest.mark.parametrize(("caller_bom", "staged_target"), [(True, False), (False, False), (False, True)])
def test_import_guard_reports_missing_symbol(tmp_path: Path, caller_bom, staged_target) -> None:
    caller, target = tmp_path / "caller.py", tmp_path / "model.py"
    model = BOM + "available = 1\n"
    target.write_text("missing = 1\n" if staged_target else model, encoding="utf-8")
    staged = {target.resolve(): model} if staged_target else None
    prefix = BOM if caller_bom else ""
    errors = check_python_local_imports(
        caller, prefix + "from model import missing\n", "", root=tmp_path, staged=staged,
    )
    assert len(errors) == 1 and "missing" in errors[0]
    assert check_python_local_imports(
        caller, prefix + "from model import available\n", "", root=tmp_path, staged=staged,
    ) == []


@pytest.mark.parametrize(("caller_bom", "target_bom"), [(True, True), (True, False), (False, True)])
def test_member_guard_reports_attribute_and_kwarg(tmp_path: Path, caller_bom, target_bom) -> None:
    caller, target = tmp_path / "caller.py", tmp_path / "model.py"
    model = "from dataclasses import dataclass\n\n@dataclass\nclass Config:\n    value: int\n"
    target.write_text((BOM if target_bom else "") + model, encoding="utf-8")
    source = (BOM if caller_bom else "") + (
        "from model import Config\n\ndef run(cfg: Config):\n"
        "    Config(wrong=1)\n    return cfg.missing\n"
    )
    errors = check_python_members_and_kwargs(caller, source, "", root=tmp_path)
    assert any("KwargError" in error and "wrong" in error for error in errors)
    assert any("AttrError" in error and "missing" in error for error in errors)
    valid = source.replace("wrong=", "value=").replace(".missing", ".value")
    assert check_python_members_and_kwargs(caller, valid, "", root=tmp_path) == []


def test_bom_function_spans(bom_file: Path) -> None:
    lines = bom_file.read_text(encoding="utf-8").splitlines()
    assert _python_function_spans(bom_file, lines) == [(1, 2, "first"), (4, 5, "second")]


def test_python_ast_consumers_match_plain_text_on_bom() -> None:
    plain = 'import json\nimport os\nimport re\nimport sys\n\ndef sample():\n    """Help text."""\n    return 42\n'
    source = BOM + plain
    skeleton = _skeleton_python(source, start_line=None, end_line=None)
    assert skeleton == _skeleton_python(plain, start_line=None, end_line=None)
    assert skeleton is not None and any("# imports" in line for line in skeleton)
    assert _extract_python_docstrings(source)[0][("sample", 6)] == "Help text."
    assert "sample" in _extract_python_public_sigs(source)
    context = _build_py_file_context(source)
    assert context is not None and context == _build_py_file_context(plain)
    assert "sample" in context.top_level_defs
    assert _compact_symbol_outline(Path("sample.py"), BOM + "def sample():\n    pass\n") == "Symbols: sample@L1"
    assert _py_symbol_span(source, "sample") == (6, 8)


def test_real_bom_python_files_parse_and_use_ast_skeleton() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "frostbyte"
    for expected in ("skeleton.py", "edit_guards.py"):
        assert (root / expected).read_bytes().startswith(BOM_UTF8)
    for path in root.rglob("*.py"):
        data = path.read_bytes()
        if not data.startswith(BOM_UTF8):
            continue
        text = data.decode("utf-8")
        assert _check_edited_syntax(path, text) is None, path
        skeleton = _skeleton_python(text, start_line=None, end_line=None)
        assert skeleton is not None, path
        plain = text.removeprefix(BOM)
        assert skeleton == _skeleton_python(plain, start_line=None, end_line=None), path
        assert _extract_python_docstrings(text) == _extract_python_docstrings(plain), path
        if path.name in {"skeleton.py", "edit_guards.py"}:
            assert any("# imports" in line for line in skeleton), path


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("tool", ["cli", "replace", "delete", "range", "target", "serena"])
def test_removing_complete_body_preserves_bom(tmp_path, newline, tool):
    path = tmp_path / "single.py"
    body = "def first():\n    return 1\n".replace("\n", newline)
    path.write_bytes((BOM + body).encode())
    if tool == "cli":
        result = edit_symbol(path, "first", content="", index_dir=tmp_path / "idx")
        assert result[0] == 0, result[1]
    elif tool == "serena":
        result = replace_in_files(BOM + body, "", root=tmp_path, relative_path=path.name)
        assert result["applied"] == 1, result.get("error")
    else:
        edit = {
            "replace": {"symbol": "first", "replacement": ""},
            "delete": {"symbol": "first", "position": "delete"},
            "range": {"start_line": 1, "end_line": 2, "replacement": ""},
            "target": {"target": BOM + body, "replacement": ""},
        }[tool]
        result = apply_edits([{"path": str(path), **edit}], root=tmp_path)
        assert result["applied"] == 1, result.get("error")
    assert path.read_bytes() == BOM_UTF8


@pytest.mark.parametrize("suffix", [".py", ".pyi", ".pyw", ".json"])
@pytest.mark.parametrize("tool", ["apply", "serena"])
def test_batch_syntax_guard_catches_compile_errors(tmp_path, suffix, tool):
    path = tmp_path / ("input" + suffix)
    source = '{"value": 1}' if suffix == ".json" else "value = 1"
    broken = '{"value": }' if suffix == ".json" else "return 1"
    original = (BOM + source + "\n").encode()
    path.write_bytes(original)
    if tool == "apply":
        result = apply_edits([{"path": str(path), "target": source, "replacement": broken}], root=tmp_path)
    else:
        result = replace_in_files(source, broken, root=tmp_path, relative_path=path.name)
    assert result["applied"] == 0 and "Syntax validation failed" in result["error"]
    assert path.read_bytes() == original


def test_replace_anchors_first_line_and_keeps_literal_bom(tmp_path):
    path = tmp_path / "input.json"
    path.write_bytes((BOM + '{"value": "old"}\r\n').encode())
    result = replace_in_files(r'^\{"value"', BOM + '{"updated"', mode="regex", root=tmp_path)
    assert result["applied"] == 1, result.get("error")
    result = replace_in_files("old", BOM + "new", root=tmp_path)
    assert result["applied"] == 1, result.get("error")
    assert path.read_bytes() == (BOM + '{"updated": "' + BOM + 'new"}\r\n').encode()


@pytest.mark.parametrize("tool", ["apply", "serena"])
@pytest.mark.parametrize("suffix, source", [(".py", "value = ("), (".json", '{"value": (}')])
def test_embedded_marker_rejected_even_when_original_invalid(tmp_path, tool, suffix, source):
    path = tmp_path / ("input" + suffix)
    original = (BOM + source + "\n").encode()
    path.write_bytes(original)
    if tool == "apply":
        result = apply_edits([{"path": str(path), "target": "(", "replacement": BOM + "("}], root=tmp_path)
    else:
        result = replace_in_files("(", BOM + "(", root=tmp_path)
    assert result["applied"] == 0 and "Syntax validation failed" in result["error"]
    assert path.read_bytes() == original


@pytest.mark.parametrize("suffix", [".py", ".pyi", ".pyw"])
def test_bom_staged_guards_for_python_sources(tmp_path, suffix):
    from frostbyte.edit_guards import snap_end_line_to_function

    caller, target = tmp_path / ("caller" + suffix), tmp_path / "model.py"
    target.write_text("Other = 1\n", encoding="utf-8")
    model = BOM + "class Config:\n    def __init__(self, value=1):\n        self.value = value\n"
    staged = {target.resolve(): model}
    source = BOM + "from model import Config\ndef run(cfg: Config):\n    return Config(wrong=1), cfg.missing\n"
    assert check_python_local_imports(caller, source, "", root=tmp_path, staged=staged) == []
    assert check_python_local_imports(caller, source.replace("import Config", "import Other"), "", root=tmp_path, staged=staged)
    errors = check_python_members_and_kwargs(caller, source, "", root=tmp_path, staged=staged)
    assert any("KwargError" in error for error in errors) and any("AttrError" in error for error in errors)
    assert snap_end_line_to_function(caller, source.splitlines(), cut_line=2, requested_end=3) == ("run", 3)


def test_bom_json_disk_readers(tmp_path):
    from frostbyte.byom.config import byom_config_path, load_byom_config
    from frostbyte.dashboard import _count_json_dict_keys
    from frostbyte.repo_map import _load_snapshot
    from frostbyte.state_store import read_json_dict, read_jsonl

    path = tmp_path / "snapshot.json"
    path.write_bytes((BOM + '{"files": {}, "sample": 1}').encode())
    expected = {"files": {}, "sample": 1}
    assert read_json_dict(path) == _load_snapshot(path) == expected
    assert _count_json_dict_keys(path) == 2
    byom_config_path(tmp_path).write_bytes((BOM + '{"port": 19191}').encode())
    assert load_byom_config(tmp_path).port == 19191
    stream = tmp_path / "data.jsonl"
    stream.write_bytes((BOM + '{"row": 1}\n' + BOM + '{"row": 2}\n{"row": 3}').encode())
    assert read_jsonl(stream) == [{"row": 1}, {"row": 3}]


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("edit, expected", [
    ({"symbol": "first", "position": "before", "replacement": BOM + "x = 1"}, "x = 1\ndef first():\n    pass\n\ndef second():\n    pass\n"),
    ({"symbol": "second", "position": "after", "replacement": BOM + "x = 1"}, "def first():\n    pass\n\ndef second():\n    pass\nx = 1\n"),
    ({"symbol": "second", "replacement": BOM + "def second():\n    return 2"}, "def first():\n    pass\n\ndef second():\n    return 2\n"),
    ({"start_line": 4, "end_line": 5, "replacement": BOM + "x = 1"}, "def first():\n    pass\n\nx = 1\n"),
])
def test_standalone_payload_bom_not_inserted(tmp_path, newline, edit, expected):
    path = tmp_path / "module.py"
    text = "def first():\n    pass\n\ndef second():\n    pass\n"
    path.write_bytes((BOM + text.replace("\n", newline)).encode())
    result = apply_edits([{"path": str(path), **edit}], root=tmp_path)
    assert result["applied"] == 1, result.get("error")
    assert path.read_bytes() == (BOM + expected.replace("\n", newline)).encode()


def test_bom_only_payload_does_not_add_line_or_pollute_diff(bom_file, tmp_path):
    rc, diff, *_ = edit_symbol(bom_file, "first", content=BOM, show_diff=True, index_dir=tmp_path / "idx")
    assert rc == 0, diff
    assert "(-2 lines" in diff and "\n+\n" not in diff and BOM not in diff
    assert bom_file.read_bytes() == BOM_UTF8 + b"\r\n" + SECOND


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_bom_anchored_target_keeps_gate_one_span(tmp_path, newline):
    path = tmp_path / "module.py"
    initial = (BOM + ("value = 1\nvalue = 1\n").replace("\n", newline)).encode()
    path.write_bytes(initial)
    tracker = ReadTracker()
    tracker.record_raw(path, 2, 2)
    edit = {"path": str(path), "target": BOM + "value = 1", "replacement": BOM + "value = 2", "replace_all": True}
    options = {"root": tmp_path, "require_raw_read": True, "read_tracker": tracker}
    rejected = apply_edits([edit], **options)
    assert rejected["applied"] == 0 and "lines 1-1" in rejected["error"]
    assert path.read_bytes() == initial
    tracker.record_raw(path, 1, 1)
    applied = apply_edits([edit], **options)
    assert applied["applied"] == 1, applied.get("error")
    assert path.read_bytes() == (BOM + ("value = 2\nvalue = 1\n").replace("\n", newline)).encode()


def test_bench_reads_bom_tasks_file(tmp_path, capsys):
    from frostbyte.cli import main

    path, out = tmp_path / "tasks.json", tmp_path / "report.json"
    path.write_bytes(BOM_UTF8 + b"[]")
    assert main(["bench", "--tasks", str(path), "--out", str(out)]) == 0
    assert out.is_file() and '"tasks": 0' in capsys.readouterr().out


@pytest.mark.parametrize("suffix, source", [(".py", 'value = "old"'), (".json", '{"value": "old"}')])
def test_apply_preserves_literal_feff(tmp_path, suffix, source):
    path = tmp_path / ("module" + suffix)
    path.write_bytes((BOM + source).encode())
    result = apply_edits([{"path": str(path), "target": "old", "replacement": BOM + "new"}], root=tmp_path)
    assert result["applied"] == 1, result.get("error")
    assert path.read_bytes() == (BOM + source.replace("old", BOM + "new")).encode()
