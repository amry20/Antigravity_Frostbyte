"""Regression coverage for UTF-8 BOMs in source parsing and edits."""
from codecs import BOM_UTF8
from pathlib import Path

import pytest

from frostbyte.composite_tools import _check_edited_syntax, apply_edits
from frostbyte.dev_tools import _build_py_file_context
from frostbyte.edit_guards import (
    _python_function_spans,
    check_python_local_imports,
    check_python_members_and_kwargs,
)
from frostbyte.ponytail_tools import _extract_python_public_sigs
from frostbyte.serena_tools import _check_syntax_basic, _extract_python_docstrings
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
    assert _build_py_file_context(source) is not None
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
        if path.name in {"skeleton.py", "edit_guards.py"}:
            assert any("# imports" in line for line in skeleton), path
