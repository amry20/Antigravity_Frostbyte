"""Suite-wide determinism: production Quality Mode is ON by default
(2026-12-20), but most of this suite was written against lean semantics.
Pin lean explicitly here; Quality Mode tests opt in/out themselves via
monkeypatch (which overrides this fixture), and
test_quality_mode_flag verifies the real unset-env default by deleting
the variable.
"""

from pathlib import Path
import tempfile
import time

import pytest


def pytest_configure(config):
    """Bind defaults before importing tests or the ReadTracker singleton."""
    session = tempfile.TemporaryDirectory(prefix="frostbyte-pytest-")
    patch = pytest.MonkeyPatch()
    for name, path in {
        "FROSTBYTE_DATA_DIR": Path(session.name) / "data",
        "FROSTBYTE_MITM_DIR": Path(session.name) / "data" / "mitm",
    }.items():
        patch.setenv(name, str(path))
    config.add_cleanup(session.cleanup)
    config.add_cleanup(patch.undo)


@pytest.fixture(autouse=True)
def _isolate_test_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FROSTBYTE_MITM_DIR", str(tmp_path / "data" / "mitm"))


@pytest.fixture(autouse=True)
def _lean_by_default_in_tests(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", "0")


@pytest.fixture(autouse=True)
def _block_long_real_sleep(monkeypatch):
    """Prevent accidental multi-second time.sleep() calls from slowing unit tests."""
    real_sleep = time.sleep

    def _guarded_sleep(seconds: float) -> None:
        if seconds >= 0.25:
            raise AssertionError(
                f"Unit test attempted real time.sleep({seconds}s); mock time.sleep explicitly."
            )
        real_sleep(seconds)

    monkeypatch.setattr(time, "sleep", _guarded_sleep)
