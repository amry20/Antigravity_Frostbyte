"""Tests for sqz-inspired features: safe mode, JSON bookkeeping stripper, regret signals, and cost estimator."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from frostbyte.cache import CommandCache
from frostbyte.condenser import condense, strip_json_bookkeeping
from frostbyte.config import Config
from frostbyte.context_store import ContextStore
from frostbyte.ledger import SavingsLedger, estimate_cached_cost_usd, format_stats_report
from frostbyte.runner import run_wrapped_command
from frostbyte.safe_mode import detect_safe_mode
from frostbyte.sandbox import execute_code


def test_detect_safe_mode_pem_and_credentials() -> None:
    pem_text = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA...\n-----END RSA PRIVATE KEY-----"
    m_pem = detect_safe_mode(pem_text)
    assert m_pem.matched is True
    assert m_pem.has_secrets is True
    assert "pem" in m_pem.reasons

    cred_text = "API_KEY=sk_live_1234567890abcdef\n"
    m_cred = detect_safe_mode(cred_text)
    assert m_cred.matched is True
    assert m_cred.has_secrets is True
    assert "credentials" in m_cred.reasons

    placeholder_text = "API_KEY=your_key_here\npassword: <redacted>\n"
    m_ph = detect_safe_mode(placeholder_text)
    assert m_ph.matched is False
    assert m_ph.has_secrets is False


def test_detect_safe_mode_stack_trace_and_sql_ddl() -> None:
    py_trace = (
        "Traceback (most recent call last):\n"
        '  File "app.py", line 10, in <module>\n'
        "    main()\n"
        "RuntimeError: boom\n"
    )
    m_py = detect_safe_mode(py_trace)
    assert m_py.matched is True
    assert m_py.has_secrets is False
    assert "stack_trace" in m_py.reasons

    ddl = "CREATE TABLE users (\n  id INTEGER PRIMARY KEY,\n  name TEXT NOT NULL\n);\n"
    m_ddl = detect_safe_mode(ddl)
    assert m_ddl.matched is True
    assert m_ddl.has_secrets is False
    assert "sql_ddl" in m_ddl.reasons


def test_condense_preserves_safe_mode_output_verbatim() -> None:
    big_trace = (
        "Traceback (most recent call last):\n"
        + "\n".join(f'  File "mod_{i}.py", line {i}, in fn_{i}\n    call_{i}()' for i in range(60))
        + "\nValueError: bad state\n"
    )
    res = condense(big_trace, max_bytes=512)
    assert res.condensed is False
    assert res.strategy.startswith("safe_mode:")
    assert "ValueError: bad state" in res.text
    assert "mod_30.py" in res.text


def test_strip_json_bookkeeping_and_condense_json_clean() -> None:
    payload = {
        "trace_id": "abc-123",
        "request_id": "req-999",
        "etag": "W/\"123\"",
        "__v": 2,
        "empty_str": "",
        "empty_list": [],
        "empty_obj": {},
        "null_field": None,
        "users": [{"id": 1, "name": "Alice", "debug_info": {"ms": 4}, "note": None}],
    }
    cleaned = strip_json_bookkeeping(payload)
    assert cleaned == {"users": [{"id": 1, "name": "Alice"}]}

    # Pad raw JSON with whitespace & bookkeeping so it exceeds max_bytes,
    # then verify condense() emits compact cleaned JSON via json_clean.
    padded = json.dumps(
        {
            **payload,
            "null_a": None,
            "null_b": None,
            "empty_c": "",
            "correlation_id": "corr-1234567890",
            "x_request_id": "xreq-1234567890",
        },
        indent=4,
    )
    res = condense(padded, max_bytes=300)
    assert res.condensed is True
    assert res.strategy == "json_clean"
    assert '"Alice"' in res.text
    assert "trace_id" not in res.text


def test_runner_skips_cache_for_safe_mode(tmp_path: Path, monkeypatch) -> None:
    cfg = Config(
        data_dir=tmp_path / "data",
        max_bytes=200,
    )

    secret_out = "API_KEY=super_secret_token_987654321\n" + ("padding\n" * 40)
    monkeypatch.setattr(
        "frostbyte.runner.execute_raw_command",
        lambda cmd, **kw: (0, secret_out),
    )

    code, out = run_wrapped_command("env", config=cfg, cwd=str(tmp_path))
    assert code == 0
    assert "super_secret_token_987654321" in out
    assert CommandCache(cfg.cache_dir).get("env", str(tmp_path.resolve())) is None


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows shell")
def test_runner_reads_current_file_after_edit_move_and_delete(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "frostbyte", llm_enabled=False)
    source = tmp_path / "source.txt"
    destination = tmp_path / "destination.txt"

    def read(path: Path) -> tuple[int, str]:
        code, output = run_wrapped_command(
            f"Get-Content {path.name}", config=config, cwd=str(tmp_path), shell_mode="powershell"
        )
        return code, output.strip()

    source.write_text("before", encoding="utf-8")
    destination.write_text("existing", encoding="utf-8")
    assert read(source) == (0, "before")
    assert read(destination) == (0, "existing")

    source.write_text("edited", encoding="utf-8")
    assert read(source) == (0, "edited")

    source.replace(destination)
    assert read(destination) == (0, "edited")
    assert read(source)[0] != 0

    destination.unlink()
    assert read(destination)[0] != 0


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows shell")
def test_runner_searches_current_file_after_edit_move_and_delete(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "frostbyte", llm_enabled=False)
    source = tmp_path / "source.txt"
    destination = tmp_path / "destination.txt"

    def search(path: Path) -> tuple[int, str]:
        return run_wrapped_command(
            f"Select-String -LiteralPath {path.name} -Pattern marker",
            config=config,
            cwd=str(tmp_path),
            shell_mode="powershell",
        )

    source.write_text("marker before\n", encoding="utf-8")
    assert "marker before" in search(source)[1]
    source.write_text("marker edited\n", encoding="utf-8")
    assert "marker edited" in search(source)[1]
    assert "marker before" not in search(source)[1]

    source.rename(destination)
    assert "marker edited" in search(destination)[1]
    assert search(source)[0] != 0
    destination.unlink()
    assert search(destination)[0] != 0


def test_sandbox_skips_indexing_secrets(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "ctx.db")
    res = execute_code(
        "python",
        "print('API_KEY=sk_live_secretvalue9999999')\nprint('line\\n' * 300)",
        max_output_bytes=200,
        store=store,
    )
    assert res.indexed_source_id is None
    assert store.stats()["sources"] == 0


def test_ledger_regret_signals_and_cost_estimator(tmp_path: Path) -> None:
    ledger = SavingsLedger(tmp_path / "ledger.jsonl")
    cwd = str(tmp_path)
    # Condensed command at t=0
    ledger.record(
        cmd="pytest -q",
        cwd=cwd,
        raw_bytes=4000,
        out_bytes=800,
        est_tokens_saved=800,
        exit_code=0,
        strategy="head_tail",
        ts="2026-12-05T10:00:00+00:00",
    )
    # Quick rerun within 60s -> regret
    ledger.record(
        cmd="pytest -q",
        cwd=cwd,
        raw_bytes=4000,
        out_bytes=800,
        est_tokens_saved=800,
        exit_code=0,
        strategy="head_tail",
        ts="2026-12-05T10:01:00+00:00",
    )
    # Bypass within 90s -> regret
    ledger.record(
        cmd="pytest -q",
        cwd=cwd,
        raw_bytes=0,
        out_bytes=0,
        est_tokens_saved=0,
        exit_code=0,
        strategy="bypass",
        ts="2026-12-05T10:01:30+00:00",
    )

    summary = ledger.summarize()
    assert summary["regret"]["quick_reruns"] == 1
    assert summary["regret"]["bypasses"] == 1
    assert summary["regret"]["total"] == 2
    assert summary["regret"]["rate_percent"] == 100.0
    assert summary["cost_estimate"]["cached_usd"] > 0
    assert summary["cost_estimate"]["uncached_usd"] > summary["cost_estimate"]["cached_usd"]

    report = format_stats_report(summary)
    assert "Regret" in report
    assert "Est. USD" in report

    est = estimate_cached_cost_usd(1_000_000, price_per_1m_in=3.0, reread_turns=8)
    # 3.0 * (1.25 + 7 * 0.10) = 3.0 * 1.95 = 5.85
    assert est["cached_usd"] == 5.85
    assert est["uncached_usd"] == 24.0
