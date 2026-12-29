"""Unified persistence seam for FrostByte data directories, atomic JSON, and JSONL logs."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol


def resolve_data_dir(env: Mapping[str, str] | None = None) -> Path:
    """Resolve FrostByte's base runtime data directory."""
    source = os.environ if env is None else env
    override = source.get("FROSTBYTE_DATA_DIR") or source.get("PLUGIN_DATA")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        local_app_data = source.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "frostbyte"
    xdg_data = source.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data).expanduser() / "frostbyte"
    return Path.home() / ".local" / "share" / "frostbyte"


def resolve_mitm_dir(env: Mapping[str, str] | None = None) -> Path:
    """Resolve FrostByte's MITM runtime directory."""
    return resolve_data_dir(env) / "mitm"


def read_json_dict(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from disk, returning None on missing or corrupt files."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    indent: int | None = None,
    trailing_newline: bool = False,
    separators: tuple[str, str] | None = None,
) -> None:
    """Atomically write JSON to ``path`` via a PID-scoped temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    kwargs: dict[str, Any] = {"ensure_ascii": False}
    if indent is not None:
        kwargs["indent"] = indent
    if separators is not None:
        kwargs["separators"] = separators
    text = json.dumps(payload, **kwargs)
    if trailing_newline:
        text += "\n"
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def append_jsonl(path: Path, entry: dict[str, Any]) -> None:
    """Best-effort append of one JSON object line to ``path``."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_jsonl(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    """Read JSON object lines from ``path``, ignoring corrupt/non-dict lines."""
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        return []
    if limit is not None and len(rows) > limit:
        return rows[-limit:]
    return rows


def read_tail_lines(path: Path, limit: int = 30) -> list[str]:
    """Read the last ``limit`` lines of ``path`` without reading huge files into memory."""
    if limit <= 0 or not path.is_file():
        return []
    try:
        file_size = path.stat().st_size
        if file_size <= 0:
            return []
        chunk_bytes = max(65536, int(limit) * 2048)
        if file_size <= chunk_bytes:
            return path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
        with path.open("rb") as fh:
            pos = file_size
            chunks: list[bytes] = []
            nl_count = 0
            while pos > 0 and nl_count <= limit:
                read_len = min(pos, chunk_bytes)
                pos -= read_len
                fh.seek(pos)
                data = fh.read(read_len)
                chunks.append(data)
                nl_count += data.count(b"\n")
                chunk_bytes *= 2
        raw_tail = b"".join(reversed(chunks))
        lines = raw_tail.decode("utf-8", errors="replace").splitlines()
        if pos > 0 and lines:
            lines = lines[1:]
        return lines[-limit:]
    except OSError:
        return []


class StateStore(Protocol):
    """Seam for atomic JSON state and append-only JSONL logs."""

    def read_json(self, key: str) -> dict[str, Any] | None: ...

    def write_json(
        self,
        key: str,
        payload: dict[str, Any],
        *,
        indent: int | None = None,
        trailing_newline: bool = False,
    ) -> None: ...

    def append_jsonl(self, key: str, entry: dict[str, Any]) -> None: ...

    def read_jsonl(self, key: str, limit: int | None = None) -> list[dict[str, Any]]: ...


class FsStateStore:
    """Filesystem adapter for :class:`StateStore`."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir if base_dir is not None else resolve_data_dir()

    def path_for(self, key: str) -> Path:
        return self.base_dir / key

    def read_json(self, key: str) -> dict[str, Any] | None:
        return read_json_dict(self.path_for(key))

    def write_json(
        self,
        key: str,
        payload: dict[str, Any],
        *,
        indent: int | None = None,
        trailing_newline: bool = False,
    ) -> None:
        atomic_write_json(
            self.path_for(key),
            payload,
            indent=indent,
            trailing_newline=trailing_newline,
        )

    def append_jsonl(self, key: str, entry: dict[str, Any]) -> None:
        append_jsonl(self.path_for(key), entry)

    def read_jsonl(self, key: str, limit: int | None = None) -> list[dict[str, Any]]:
        return read_jsonl(self.path_for(key), limit=limit)


class MemoryStateStore:
    """In-memory adapter for :class:`StateStore` used in unit tests."""

    def __init__(self) -> None:
        self._json: dict[str, dict[str, Any]] = {}
        self._jsonl: dict[str, list[dict[str, Any]]] = {}

    def read_json(self, key: str) -> dict[str, Any] | None:
        val = self._json.get(key)
        return dict(val) if val is not None else None

    def write_json(
        self,
        key: str,
        payload: dict[str, Any],
        *,
        indent: int | None = None,
        trailing_newline: bool = False,
    ) -> None:
        del indent, trailing_newline
        self._json[key] = dict(payload)

    def append_jsonl(self, key: str, entry: dict[str, Any]) -> None:
        self._jsonl.setdefault(key, []).append(dict(entry))

    def read_jsonl(self, key: str, limit: int | None = None) -> list[dict[str, Any]]:
        rows = list(self._jsonl.get(key, ()))
        if limit is not None and len(rows) > limit:
            return rows[-limit:]
        return rows
