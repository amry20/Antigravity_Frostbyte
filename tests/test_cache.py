"""Unit tests for TTL command cache."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import tests._path  # noqa: F401
from frostbyte.cache import CommandCache, is_idempotent_command


class TestCache(unittest.TestCase):
    def test_idempotent_command_detection(self) -> None:
        self.assertTrue(is_idempotent_command("git status"))
        self.assertTrue(is_idempotent_command("git diff --stat"))
        self.assertTrue(is_idempotent_command("ls -la"))
        self.assertTrue(is_idempotent_command("Get-ChildItem -Force"))
        self.assertTrue(is_idempotent_command("rg foo src/"))
        self.assertTrue(is_idempotent_command('rg -n "foo|bar;baz" src/'))
        self.assertTrue(is_idempotent_command("rg -n 'foo|bar|$baz' src/"))
        self.assertTrue(is_idempotent_command('findstr /s "foo" src\\*'))
        self.assertTrue(is_idempotent_command("cat pyproject.toml"))
        self.assertTrue(is_idempotent_command("Get-Content README.md"))
        self.assertFalse(is_idempotent_command("Select-String -Path README.md -Pattern hello"))
        self.assertFalse(is_idempotent_command("Select-String hello *.md | Select-Object -First 1"))
        self.assertFalse(is_idempotent_command("git commit -m test"))
        self.assertFalse(is_idempotent_command("git status && rm -rf tmp"))
        self.assertFalse(is_idempotent_command("rg foo src/ | head -n 5"))
        self.assertFalse(is_idempotent_command('rg "$HOME" src/'))
        self.assertFalse(is_idempotent_command('rg "unclosed src/'))
        self.assertFalse(is_idempotent_command("ls > out.txt"))
        self.assertTrue(is_idempotent_command('git -C "D:\\My Repo" status'))
        self.assertTrue(is_idempotent_command("git --no-pager diff --stat"))
        self.assertTrue(is_idempotent_command("Get-ChildItem src | Select-Object Name, Length"))
        self.assertFalse(is_idempotent_command("Get-ChildItem src | ForEach-Object { rm $_.FullName }"))

    def test_put_get_ttl_and_flush(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = CommandCache(Path(tmp) / "cache", ttl_seconds=300)
            stored = cache.put(
                "git status",
                "/repo",
                output="clean",
                exit_code=0,
                raw_bytes=100,
                out_bytes=5,
                strategy="clean",
                now=1000.0,
            )
            self.assertTrue(stored)

            hit = cache.get("git status", "/repo", now=1100.0)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit.output, "clean")

            expired = cache.get("git status", "/repo", now=1400.0)
            self.assertIsNone(expired)

            # Non-zero exit codes must never be cached
            self.assertFalse(
                cache.put(
                    "git status",
                    "/repo",
                    output="fatal",
                    exit_code=128,
                    raw_bytes=5,
                    out_bytes=5,
                    strategy="clean",
                    now=1500.0,
                )
            )

            cache.put(
                "ls -la",
                "/repo",
                output="a\nb",
                exit_code=0,
                raw_bytes=10,
                out_bytes=3,
                strategy="passthrough",
                now=1500.0,
            )
            self.assertEqual(cache.flush(), 1)
            self.assertIsNone(cache.get("ls -la", "/repo", now=1501.0))


if __name__ == "__main__":
    unittest.main()
