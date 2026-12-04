"""Unit tests for the StateStore persistence seam."""

from __future__ import annotations

import os
from pathlib import Path

from frostbyte.state_store import (
    FsStateStore,
    MemoryStateStore,
    atomic_write_json,
    read_json_dict,
    read_jsonl,
    read_tail_lines,
    resolve_data_dir,
    resolve_mitm_dir,
)


def test_resolve_data_dir_respects_override_and_mitm_subdir() -> None:
    env = {"FROSTBYTE_DATA_DIR": "/tmp/custom-fb", "LOCALAPPDATA": "/ignored"}
    assert resolve_data_dir(env) == Path("/tmp/custom-fb")
    assert resolve_mitm_dir(env) == Path("/tmp/custom-fb") / "mitm"


def test_resolve_data_dir_respects_platform_env() -> None:
    if os.name == "nt":
        assert resolve_data_dir({"LOCALAPPDATA": "C:/Users/test/AppData/Local"}) == Path(
            "C:/Users/test/AppData/Local/frostbyte"
        )
    else:
        assert resolve_data_dir({"XDG_DATA_HOME": "/tmp/xdg"}) == Path("/tmp/xdg/frostbyte")


def test_memory_and_fs_state_store_parity(tmp_path: Path) -> None:
    for store in (MemoryStateStore(), FsStateStore(tmp_path)):
        assert store.read_json("missing.json") is None
        store.write_json("state/cfg.json", {"a": 1, "b": "ok"}, indent=2, trailing_newline=True)
        assert store.read_json("state/cfg.json") == {"a": 1, "b": "ok"}

        store.append_jsonl("logs/events.jsonl", {"n": 1})
        store.append_jsonl("logs/events.jsonl", {"n": 2})
        store.append_jsonl("logs/events.jsonl", {"n": 3})
        assert store.read_jsonl("logs/events.jsonl") == [{"n": 1}, {"n": 2}, {"n": 3}]
        assert store.read_jsonl("logs/events.jsonl", limit=2) == [{"n": 2}, {"n": 3}]


def test_read_json_and_jsonl_tolerate_corrupt_files(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    assert read_json_dict(bad_json) is None

    log_path = tmp_path / "mixed.jsonl"
    log_path.write_text('{"ok": 1}\nnot-json\n[1, 2]\n{"ok": 2}\n', encoding="utf-8")
    assert read_jsonl(log_path) == [{"ok": 1}, {"ok": 2}]
    assert read_tail_lines(log_path, limit=2) == ["[1, 2]", '{"ok": 2}']

    target = tmp_path / "atomic.json"
    atomic_write_json(target, {"x": 42})
    assert read_json_dict(target) == {"x": 42}
