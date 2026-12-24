"""Regression tests: symbol slice follows Python re-export chains.

Challenger feedback (epoch-report session): `NEEDS_CONTEXT: mitm_summarizer.py:FrozenPrefixStore`
hit a star-import re-export, the broker returned the module header + a request for an
explicit range, and one read hop was wasted. The broker now follows re-export chains
(<= 3 hops, workspace-scoped, cycle-safe) to the definition file.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import debate_engine
from frostbyte import smart_router


def _mk(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


class ReexportSliceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        self.impl = _mk(
            self.ws / "pkg" / "impl.py",
            "# impl\nimport os\n\n\nclass FrozenPrefixStore:\n    def load(self):\n        return 1\n\n\n"
            + "\n".join(f"TAIL_{i} = {i}" for i in range(60)),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_relative_import_follow(self) -> None:
        api = _mk(self.ws / "pkg" / "api.py", "from .impl import FrozenPrefixStore\n\n__all__ = ['FrozenPrefixStore']\n")
        label, snippet = smart_router._slice_file_by_spec(
            api, "pkg/api.py", "FrozenPrefixStore", 8192, root=self.ws / "pkg" / ".."
        )
        self.assertIn("pkg/impl.py", label)
        self.assertIn("class FrozenPrefixStore", snippet)

    def test_star_import_follow(self) -> None:
        star = _mk(self.ws / "pkg" / "star.py", "from .impl import *  # noqa\n\nX = 1\n")
        label, snippet = smart_router._slice_file_by_spec(
            star, "pkg/star.py", "FrozenPrefixStore", 8192, root=self.ws
        )
        self.assertIn("pkg/impl.py", label)
        self.assertIn("class FrozenPrefixStore", snippet)

    def test_absolute_import_src_layout_follow(self) -> None:
        _mk(self.ws / "src" / "frostbyte" / "impl2.py", "class Widget:\n    def go(self):\n        return 2\n")
        api2 = _mk(self.ws / "src" / "frostbyte" / "api2.py", "from frostbyte.impl2 import Widget\n")
        label, snippet = smart_router._slice_file_by_spec(
            api2, "src/frostbyte/api2.py", "Widget", 8192, root=self.ws
        )
        self.assertIn("src/frostbyte/impl2.py", label)
        self.assertIn("class Widget", snippet)

    def test_chained_reexport_follow(self) -> None:
        middle = _mk(self.ws / "pkg" / "middle.py", "from .impl import FrozenPrefixStore  # re-export\n")
        outer = _mk(self.ws / "pkg" / "outer.py", "from .middle import FrozenPrefixStore\n")
        label, snippet = smart_router._slice_file_by_spec(
            outer, "pkg/outer.py", "FrozenPrefixStore", 8192, root=self.ws
        )
        self.assertIn("pkg/impl.py", label)
        self.assertIn("class FrozenPrefixStore", snippet)
        self.assertTrue(middle.is_file())

    def test_cycle_is_bounded(self) -> None:
        a = _mk(self.ws / "pkg" / "a.py", "from .b import Ghost\n")
        _mk(self.ws / "pkg" / "b.py", "from .a import Ghost\n")
        label, snippet = smart_router._slice_file_by_spec(a, "pkg/a.py", "Ghost", 8192, root=self.ws)
        self.assertIn("not found", snippet)

    def test_not_found_message_lists_candidates(self) -> None:
        api = _mk(self.ws / "pkg" / "api_nf.py", "from .impl import FrozenPrefixStore\n")
        label, snippet = smart_router._slice_file_by_spec(api, "pkg/api_nf.py", "MissingThing", 8192, root=self.ws)
        self.assertIn("not found", snippet)
        self.assertIn("check", snippet)

    def test_same_file_symbol_unchanged(self) -> None:
        label, snippet = smart_router._slice_file_by_spec(
            self.impl, "pkg/impl.py", "FrozenPrefixStore", 8192, root=self.ws
        )
        self.assertIn("pkg/impl.py", label)
        self.assertIn("class FrozenPrefixStore", snippet)

    def test_pack_local_context_follows_reexport(self) -> None:
        api = _mk(self.ws / "pkg" / "api2.py", "from .impl import FrozenPrefixStore\n")
        block, files, hints = smart_router.pack_local_context(
            "",
            [f"{api.relative_to(self.ws).as_posix()}:FrozenPrefixStore"],
            cwd=self.ws,
            max_files=2,
            max_file_bytes=4096,
            max_total_bytes=8192,
        )
        self.assertIn("class FrozenPrefixStore", block)
        self.assertIn("pkg/impl.py", block)

    def test_line_range_path_unchanged(self) -> None:
        label, snippet = smart_router._slice_file_by_spec(self.impl, "pkg/impl.py", "1-3", 8192, root=self.ws)
        self.assertIn("pkg/impl.py:1-3", label)
        self.assertIn("L1: # impl", snippet)


class PromptGuidanceTests(unittest.TestCase):
    def test_challenger_prompt_prefers_explicit_ranges(self) -> None:
        prompt = debate_engine.build_debate_prompt({"goal_summary": "g"}, "challenger")
        self.assertIn("Prefer explicit path:start-end ranges", prompt)
        self.assertIn("re-export chains", prompt)


if __name__ == "__main__":
    unittest.main()