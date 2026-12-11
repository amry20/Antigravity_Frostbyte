"""Unit tests for JSONL savings ledger."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import tests._path  # noqa: F401
from frostbyte.ledger import SavingsLedger, format_stats_report


class TestLedger(unittest.TestCase):
    def test_record_and_summarize(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            ledger = SavingsLedger(ledger_path)

            ledger.record(
                cmd="pytest",
                cwd="/proj",
                raw_bytes=4000,
                out_bytes=800,
                est_tokens_saved=800,
                exit_code=0,
                cached=False,
                strategy="head_tail",
                ts="2026-11-30T10:00:00+00:00",
            )
            # Inject corrupt line to ensure resilience
            with ledger_path.open("a", encoding="utf-8") as fh:
                fh.write("{corrupt json line\n")

            ledger.record(
                cmd="git status",
                cwd="/proj",
                raw_bytes=1200,
                out_bytes=400,
                est_tokens_saved=200,
                exit_code=0,
                cached=True,
                strategy="cache:clean",
                ts="2026-11-30T10:05:00+00:00",
            )

            summary = ledger.summarize()
            self.assertEqual(summary["total_commands"], 2)
            self.assertEqual(summary["cache_hits"], 1)
            self.assertEqual(summary["total_raw_bytes"], 5200)
            self.assertEqual(summary["total_out_bytes"], 1200)
            self.assertEqual(summary["total_bytes_saved"], 4000)
            self.assertEqual(summary["total_est_tokens_saved"], 1000)

            report = format_stats_report(summary)
            self.assertIn("AntigravityFrostByte Savings Summary", report)
            self.assertIn("pytest", report)

    def test_summarize_separates_disk_scan_strategies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = SavingsLedger(Path(tmp) / "ledger.jsonl")
            ledger.record(
                cmd="pytest",
                cwd="/proj",
                raw_bytes=4000,
                out_bytes=800,
                est_tokens_saved=800,
                exit_code=0,
                strategy="head_tail",
            )
            ledger.record(
                cmd="frostbyte map /proj",
                cwd="/proj",
                raw_bytes=400_000,
                out_bytes=4_000,
                est_tokens_saved=99_000,
                exit_code=0,
                strategy="repo_map_update",
            )
            summary = ledger.summarize()
            self.assertEqual(summary["cli_est_tokens_saved"], 800)
            self.assertEqual(summary["disk_scan_est_tokens_saved"], 99_000)
            self.assertEqual(summary["total_est_tokens_saved"], 99_800)
            report = format_stats_report(summary)
            self.assertIn("CLI stdout/file: ~800", report)
            self.assertIn("repo_map/refs disk-scan: ~99000", report)


if __name__ == "__main__":
    unittest.main()
