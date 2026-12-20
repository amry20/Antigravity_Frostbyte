"""Verify the suite-wide _block_long_real_sleep autouse fixture in tests/conftest.py."""

from __future__ import annotations

import time

import pytest


def test_block_long_real_sleep() -> None:
    with pytest.raises(AssertionError, match=r"real time\.sleep\(0\.5s\)"):
        time.sleep(0.5)
