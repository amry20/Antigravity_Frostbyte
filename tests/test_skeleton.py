"""Tests for AST/logic skeleton, scoped query filter, and tighter per-turn budgets."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

from frostbyte.composite_tools import DEFAULT_SLICE_MAX_BYTES, SAFE_INLINE_OUTLINE_MAX_BYTES, read_slices
from frostbyte.config import Config
from frostbyte.context_store import ContextStore
from frostbyte.mcp_server import handle_mcp_request
from frostbyte.skeleton import filter_by_query, format_skeleton
from frostbyte.turn_budget import budget_new_tool_batch


def test_python_skeleton_compresses_and_keeps_logic_and_lines(tmp_path: Path) -> None:
    src = tmp_path / "sample.py"
    src.write_text(
        '''"""Very long module docstring explaining everything in verbose prose.

More prose that burns tokens without helping structural inspection.
"""
import os
import sys
import json
import re
from pathlib import Path

BIG_MAP = {
    "k1": 1,
    "k2": 2,
    "k3": 3,
    "k4": 4,
    "k5": 5,
    "k6": 6,
}

class Guard:
    """Verbose class docstring."""

    def check(self, origin: str, model: str) -> bool:
        """Verbose method docstring explaining checks."""
        # A noisy comment
        logger.debug("checking %s", origin)
        if "claude" in model.lower():
            return False
        elif origin == "null":
            raise ValueError("blocked origin")
        return True
''',
        encoding="utf-8",
    )
    rc, out, raw_b, out_b = format_skeleton(src, max_bytes=4000)
    assert rc == 0
    assert out_b < raw_b
    assert "# imports (5):" in out
    assert "# 6 keys" in out
    assert "class Guard:" in out
    assert "def check(self, origin: str, model: str) -> bool:" in out
    assert 'if \'claude\' in model.lower():' in out or 'if "claude" in model.lower():' in out
    assert "raise ValueError(" in out
    assert "Verbose class docstring" not in out
    assert "logger.debug" not in out


def test_generic_go_skeleton_strips_comments_and_keeps_branches(tmp_path: Path) -> None:
    src = tmp_path / "guard.go"
    src.write_text(
        """package server
/* block comment
   spanning lines */
// single line comment
func protectAdminAPI(origin string) bool {
    if origin == "" {
        return true
    }
    return false
}
""",
        encoding="utf-8",
    )
    rc, out, raw_b, out_b = format_skeleton(src, max_bytes=4000)
    assert rc == 0
    assert "func protectAdminAPI(origin string) bool" in out
    assert 'if origin == ""' in out
    assert "block comment" not in out
    assert "single line comment" not in out


def test_filter_by_query_markdown_returns_only_matching_bullets(tmp_path: Path) -> None:
    doc = tmp_path / "MEMORY.md"
    doc.write_text(
        """# Project Memory

## Architecture
- **Supervisor**: Windows Job Object keeps child processes clean.
- **BYOM Gateway**: Multi-provider router with Anthropic and Codex translators.

## Old History
- **Unrelated Legacy Item**: Lots of filler text about legacy web relay that should not match.
""",
        encoding="utf-8",
    )
    rc, out, _, _ = filter_by_query(doc, "byom")
    assert rc == 0
    assert "## Architecture" in out
    assert "BYOM Gateway" in out
    assert "Unrelated Legacy Item" not in out
    assert "Supervisor" not in out

    rc2, out2, _, _ = filter_by_query(doc, "nonexistent_topic_xyz")
    assert rc2 == 0
    assert "headings:" in out2
    assert "## Architecture" in out2


def test_mcp_read_slices_skeleton_and_query_and_tight_defaults(tmp_path: Path) -> None:
    py_file = tmp_path / "mod.py"
    py_file.write_text(
        '"""Doc."""\n\ndef alpha(x: int) -> int:\n    """Long doc."""\n    if x > 0:\n        return x * 2\n    return 0\n',
        encoding="utf-8",
    )
    req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "fb_read_slices",
            "arguments": {"requests": [{"path": str(py_file), "skeleton": True}]},
        },
    }
    cfg = Config(data_dir=tmp_path)
    resp = handle_mcp_request(req, cfg)
    txt = resp["result"]["content"][0]["text"]
    assert "(skeleton)" in txt
    assert "def alpha(x: int) -> int:" in txt
    assert "Long doc" not in txt

    req_q = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "fb_read_slices",
            "arguments": {"requests": [{"path": str(py_file), "query": "return x * 2"}]},
        },
    }
    resp_q = handle_mcp_request(req_q, cfg)
    txt_q = resp_q["result"]["content"][0]["text"]
    assert "(query)" in txt_q
    assert "def alpha(x: int) -> int:  # enclosing" in txt_q
    assert "return x * 2" in txt_q


def test_raw_truncation_suggests_skeleton_and_tighter_budgets(tmp_path: Path) -> None:
    big = tmp_path / "big.py"
    big.write_text("\n".join(f"x_{i} = {i}  # padding line to exceed default cap" for i in range(400)), encoding="utf-8")
    out = read_slices([{"path": str(big), "start_line": 1, "end_line": 400}])
    assert len(out.encode("utf-8")) <= DEFAULT_SLICE_MAX_BYTES
    assert DEFAULT_SLICE_MAX_BYTES == 5200
    assert SAFE_INLINE_OUTLINE_MAX_BYTES == 5200
    assert "skeleton=true" in out

    cfg = Config(data_dir=tmp_path)
    assert cfg.guard_read_turn_max_bytes == 12288

    store = ContextStore(tmp_path / "ctx.db")
    batch = [{
        "role": "user",
        "parts": [
            {"functionResponse": {"name": "fb_batch_search", "id": str(i), "response": {"text": "evidence\n" * 600}}}
            for i in range(3)
        ],
    }]
    out_b, changed, _, _ = budget_new_tool_batch(batch, start=0, store=store)
    assert changed
    assert len(json.dumps(out_b).encode("utf-8")) <= 10500

    with mock.patch.dict(os.environ, {"FROSTBYTE_TURN_BUDGET_MAX_BYTES": "4096"}):
        out_env, changed_env, _, _ = budget_new_tool_batch(batch, start=0, store=store)
        assert changed_env
        assert len(json.dumps(out_env).encode("utf-8")) < len(json.dumps(out_b).encode("utf-8"))


def test_skeleton_real_repo_compression_ratio() -> None:
    target = Path("src/frostbyte/byom/translators/anthropic.py")
    if not target.is_file():
        return
    rc, out, raw_b, out_b = format_skeleton(target, max_bytes=16000)
    assert rc == 0
    assert out_b <= int(raw_b * 0.50), f"expected >=50% compression, got {raw_b} -> {out_b}"
    assert "gemini_to_anthropic_messages" in out
    assert "is_official_anthropic_url" in out
