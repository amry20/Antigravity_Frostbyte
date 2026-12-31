from pathlib import Path

import pytest

from frostbyte import headshot


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    target = tmp_path / "src" / "app" / "billing.py"
    target.parent.mkdir(parents=True)
    target.write_text("def charge_invoice():\n    return True\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("prompt", [
    'Saya butuh second opinion. Contoh prompt: "baca src/app/billing.py::charge_invoice". Bagaimana evaluasinya?',
    'Contoh prompt S1B menanam src/app/billing.py::charge_invoice sebagai target. Berikan rekomendasi.',
    'Explain the example `src/app/billing.py::charge_invoice` in this evaluation.',
    'Dalam log tertulis "baca src/app/billing.py::charge_invoice"; jelaskan masalahnya.',
])
def test_examples_do_not_take_deterministic_anchor_path(repo: Path, tmp_path: Path, prompt: str) -> None:
    calls = []

    def router(text: str, **kwargs: object) -> dict:
        calls.append(text)
        return {"action": "skip", "targets": [], "reason": "discussion"}

    pack = headshot.build_headshot_pack(prompt, repo, auto_index_cbm=False, tier2_caller=router, tier2_cache_dir=tmp_path / "cache")
    assert calls
    assert pack.targets == []
    assert pack.inferred_telemetry.get("mode") != "deterministic_fast_path"


def test_direct_quoted_path_still_uses_fast_path(repo: Path) -> None:
    def router(*args: object, **kwargs: object) -> dict:
        raise AssertionError("direct anchor must not call router")

    pack = headshot.build_headshot_pack('perbaiki `src/app/billing.py::charge_invoice`', repo, auto_index_cbm=False, tier2_caller=router)
    assert any(t["path"] == "src/app/billing.py" for t in pack.targets)
    assert pack.inferred_telemetry.get("mode") == "deterministic_fast_path"
