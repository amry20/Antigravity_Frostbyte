from __future__ import annotations

import json
from pathlib import Path

from frostbyte import cli
from frostbyte.batch_tools import session_snapshot
from frostbyte.composite_tools import apply_edits
from frostbyte.edit_guards import ReadTracker
from frostbyte.ponytail_tools import (
    build_reuse_symbol_map,
    detect_breaking_signature_changes,
    format_shortcut_debt_report,
    scan_shortcut_debt,
)


def test_build_reuse_symbol_map_prioritizes_shared_and_skips_tests(tmp_path: Path) -> None:
    (tmp_path / "helpers").mkdir()
    (tmp_path / "helpers" / "fmt.py").write_text(
        "def format_price(v: float) -> str:\n    return f'${v:.2f}'\n\n"
        "def _internal() -> None:\n    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "api.ts").write_text(
        "export function fetchOrders() { return []; }\nexport interface OrderItem { id: string }\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_fmt.py").write_text(
        "def test_format_price():\n    assert True\n",
        encoding="utf-8",
    )

    rmap = build_reuse_symbol_map(tmp_path, max_chars=800)
    assert "helpers/: format_price" in rmap
    assert "web/: fetchOrders, OrderItem" in rmap
    assert "_internal" not in rmap
    assert "test_format_price" not in rmap
    assert rmap.index("helpers/:") < rmap.index("web/:")

    snap = session_snapshot(str(tmp_path), max_bytes=2048)
    assert "Reuse map" in snap
    assert "format_price" in snap
    assert len(snap.encode("utf-8")) <= 2048


def test_detect_breaking_signature_changes_warns_only_on_real_caller_risk(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    mod_a = src / "auth.py"
    mod_b = src / "routes.py"
    mod_a.write_text(
        "def verify_token(token: str) -> bool:\n    return bool(token)\n\n"
        "def _private_helper(x: int) -> int:\n    return x\n",
        encoding="utf-8",
    )
    mod_b.write_text(
        "from src.auth import verify_token\n\n"
        "def handle(t: str) -> bool:\n    return verify_token(t)\n",
        encoding="utf-8",
    )

    tracker = ReadTracker()
    tracker.record_raw(mod_a, 1, 10)
    tracker.record_raw(mod_b, 1, 10)

    # 1. Adding an OPTIONAL parameter -> NO breaking warning
    res_safe = apply_edits(
        [
            {
                "path": str(mod_a),
                "target": "def verify_token(token: str) -> bool:",
                "replacement": "def verify_token(token: str, strict: bool = False) -> bool:",
            }
        ],
        root=tmp_path,
        read_tracker=tracker,
    )
    assert not res_safe.get("error")
    assert not res_safe.get("caller_warnings")

    # 2. Adding a NEW REQUIRED parameter while routes.py is untouched -> emits [caller-risk]
    res_break = apply_edits(
        [
            {
                "path": str(mod_a),
                "target": "def verify_token(token: str, strict: bool = False) -> bool:",
                "replacement": "def verify_token(token: str, audience: str, strict: bool = False) -> bool:",
            }
        ],
        root=tmp_path,
        read_tracker=tracker,
    )
    assert not res_break.get("error")
    warnings = res_break.get("caller_warnings") or []
    assert len(warnings) == 1
    assert "[caller-risk]" in warnings[0]
    assert "verify_token" in warnings[0]
    assert "audience" in warnings[0]
    assert "src/routes.py" in warnings[0]

    # 3. Updating BOTH auth.py and routes.py in the same batch -> NO untouched caller warning
    old_a = mod_a.read_bytes()
    old_b = mod_b.read_bytes()
    warns_both = detect_breaking_signature_changes(
        {
            mod_a: "def check_token(token: str) -> bool:\n    return bool(token)\n",
            mod_b: "from src.auth import check_token\n",
        },
        {mod_a: old_a, mod_b: old_b},
        set(),
        root=tmp_path,
    )
    assert warns_both == []


def test_scan_shortcut_debt_and_cli(tmp_path: Path, capsys) -> None:
    (tmp_path / "clean.py").write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
    clean_rep = scan_shortcut_debt(tmp_path)
    assert clean_rep["count"] == 0
    assert format_shortcut_debt_report(clean_rep) == "No shortcut debt. Clean ledger."

    (tmp_path / "cache.py").write_text(
        "# shortcut: in-memory dict, move to sqlite when entries > 10k\n"
        "CACHE = {}\n",
        encoding="utf-8",
    )
    (tmp_path / "ui.ts").write_text(
        "// shortcut: hardcoded retry count\n"
        "export const RETRIES = 3;\n",
        encoding="utf-8",
    )
    rep = scan_shortcut_debt(tmp_path)
    assert rep["count"] == 2
    assert rep["no_trigger_count"] == 1
    rendered = format_shortcut_debt_report(rep)
    assert "cache.py:1" in rendered
    assert "ui.ts:1" in rendered
    assert "[NO TRIGGER]" in rendered
    assert "2 markers, 1 with no trigger." in rendered

    rc = cli.main(["debt", "--root", str(tmp_path), "--json"])
    assert rc == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["count"] == 2
    assert captured["no_trigger_count"] == 1
