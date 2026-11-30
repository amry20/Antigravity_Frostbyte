"""Unit tests for optional Level 2 semantic LLM condenser with fallback."""

from __future__ import annotations

import unittest

import tests._path  # noqa: F401
from frozenbyte.llm_condenser import condense_with_optional_llm


class TestLLMCondenser(unittest.TestCase):
    def test_falls_back_to_level1_when_disabled_or_no_key(self) -> None:
        raw = "\n".join(f"line {i} " + ("x" * 80) for i in range(200))
        res = condense_with_optional_llm(
            raw,
            cmd="pytest",
            max_bytes=1200,
            llm_enabled=True,
            llm_min_bytes=1000,
            api_key="",
        )
        self.assertTrue(res.condensed)
        self.assertNotEqual(res.strategy, "llm_flash")

    def test_uses_llm_when_enabled_and_smaller(self) -> None:
        raw = "\n".join(f"build step {i} " + ("x" * 80) for i in range(200))

        def fake_transport(**kwargs: object) -> str:
            self.assertEqual(kwargs["timeout_seconds"], 3.0)
            return "Build failed at step 120 (exit code 1)."

        res = condense_with_optional_llm(
            raw,
            cmd="npm run build",
            max_bytes=1200,
            llm_enabled=True,
            llm_min_bytes=2000,
            api_key="test-key",
            transport=fake_transport,
        )
        self.assertEqual(res.strategy, "llm_flash")
        self.assertIn("Build failed at step 120", res.text)

    def test_timeout_falls_back_cleanly_to_level1(self) -> None:
        raw = "\n".join(f"log entry {i} " + ("x" * 80) for i in range(200))

        def failing_transport(**_kwargs: object) -> str:
            raise TimeoutError("3s budget exceeded")

        res = condense_with_optional_llm(
            raw,
            cmd="cargo test",
            max_bytes=1200,
            llm_enabled=True,
            llm_min_bytes=2000,
            api_key="test-key",
            transport=failing_transport,
        )
        self.assertTrue(res.condensed)
        self.assertIn("head_tail", res.strategy)


if __name__ == "__main__":
    unittest.main()
