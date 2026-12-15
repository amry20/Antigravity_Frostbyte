from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

import pytest

from frostbyte import cli, relay_doctor, web_relay_cdp, web_relay_store

_VALID_COOKIE = "__Secure-1PSID=abc; __Secure-3PSID=def; __Secure-1PSIDTS=ts1; __Secure-1PSIDCC=cc1; SAPISID=sap1"


def _start_mock_cdp_server(browser_name: str = "Chrome/135.0.0.0") -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/json/version":
                body = json.dumps({"Browser": browser_name, "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/browser/abc"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


def test_relay_doctor_uninitialized_dir_is_strictly_readonly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FROSTBYTE_GEMINI_COOKIE", raising=False)
    monkeypatch.setattr(web_relay_cdp, "find_cdp_browser", lambda: None)
    missing_dir = tmp_path / "nonexistent_web_relay"

    report = relay_doctor.build_relay_doctor_report(
        base_dir=missing_dir,
        cdp_port=1,  # unreachable loopback port
        cdp_timeout_sec=0.2,
    )

    assert not missing_dir.exists(), "relay-doctor must never create missing directories"
    assert report["relay_dir_exists"] is False
    assert report["overall_severity"] == "critical"
    assert report["exit_code"] == 2
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["account"]["severity"] == "critical"
    assert by_name["account"]["action"]
    assert by_name["cookie"]["severity"] == "critical"
    assert by_name["cdp"]["severity"] == "warning"
    assert by_name["locks"]["severity"] == "ok"
    assert by_name["tasks"]["severity"] == "ok"


def test_relay_doctor_corrupt_state_and_task_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FROSTBYTE_GEMINI_COOKIE", raising=False)
    rdir = tmp_path / "web_relay"
    rdir.mkdir(parents=True)
    (rdir / "accounts_meta.json").write_text("{corrupt json", encoding="utf-8")
    tdir = rdir / "tasks"
    tdir.mkdir()
    (tdir / "task_deadbeef01.json").write_text("not-json", encoding="utf-8")

    report = relay_doctor.build_relay_doctor_report(base_dir=rdir, cdp_port=1, cdp_timeout_sec=0.2)
    assert report["overall_severity"] == "critical"
    assert report["exit_code"] == 2
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["account"]["severity"] == "critical"
    assert "corrupt_json" in by_name["account"]["summary"]
    assert by_name["tasks"]["severity"] == "warning"
    assert len(by_name["tasks"]["details"]["corrupt"]) == 1


def test_relay_doctor_healthy_all_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FROSTBYTE_GEMINI_COOKIE", raising=False)
    rdir = tmp_path / "web_relay"
    now = time.time()
    web_relay_store.save_cookie(_VALID_COOKIE, base_dir=rdir)
    web_relay_store.save_state(
        {
            "account_email": "user@example.com",
            "logged_in": True,
            "last_cdp_refresh_at": now - 120.0,
            "wr_uses_since_cdp_refresh": 2,
        },
        base_dir=rdir,
    )
    # Create an idle lockfile to ensure idle locks are not flagged.
    with web_relay_store.relay_turn_lock("ws_abc123", base_dir=rdir):
        pass

    server, port = _start_mock_cdp_server("Chrome/135.0.0.0")
    try:
        report = relay_doctor.build_relay_doctor_report(
            base_dir=rdir,
            cdp_port=port,
            cdp_timeout_sec=1.0,
            now_ts=now,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert report["overall_severity"] == "ok"
    assert report["exit_code"] == 0
    for chk in report["checks"]:
        assert chk["severity"] == "ok", f"expected ok for {chk['name']}: {chk}"


def test_relay_doctor_stale_cookie_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FROSTBYTE_GEMINI_COOKIE", raising=False)
    rdir = tmp_path / "web_relay"
    now = time.time()
    web_relay_store.save_cookie(_VALID_COOKIE, base_dir=rdir)
    web_relay_store.save_state(
        {
            "account_email": "user@example.com",
            "logged_in": True,
            "last_cdp_refresh_at": now - (30 * 3600.0),
        },
        base_dir=rdir,
    )
    server, port = _start_mock_cdp_server()
    try:
        report = relay_doctor.build_relay_doctor_report(
            base_dir=rdir,
            cdp_port=port,
            cookie_stale_hours=24.0,
            now_ts=now,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert report["overall_severity"] == "warning"
    assert report["exit_code"] == 1
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["cookie"]["severity"] == "warning"
    assert by_name["cookie"]["details"]["freshness"] == "stale"


def test_relay_doctor_detects_held_and_stale_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FROSTBYTE_GEMINI_COOKIE", raising=False)
    rdir = tmp_path / "web_relay"
    now = time.time()
    web_relay_store.save_cookie(_VALID_COOKIE, base_dir=rdir)
    web_relay_store.save_state({"account_email": "u@example.com", "logged_in": True, "last_cdp_refresh_at": now}, base_dir=rdir)

    lock_path = web_relay_store.relays_dir_path(rdir) / ".ws_busy.turn.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        web_relay_store._lock_fd(fd, timeout_sec=1.0)
        server, port = _start_mock_cdp_server()
        try:
            # Fresh held lock -> warning
            rep_held = relay_doctor.build_relay_doctor_report(
                base_dir=rdir,
                cdp_port=port,
                stale_lock_seconds=180.0,
                now_ts=now + 10.0,
            )
            by_name_held = {c["name"]: c for c in rep_held["checks"]}
            assert by_name_held["locks"]["severity"] == "warning"
            assert len(by_name_held["locks"]["details"]["held"]) == 1

            # Old held lock -> stale -> critical
            rep_stale = relay_doctor.build_relay_doctor_report(
                base_dir=rdir,
                cdp_port=port,
                stale_lock_seconds=180.0,
                now_ts=now + 500.0,
            )
            by_name_stale = {c["name"]: c for c in rep_stale["checks"]}
            assert by_name_stale["locks"]["severity"] == "critical"
            assert len(by_name_stale["locks"]["details"]["stale"]) == 1
            assert rep_stale["exit_code"] == 2
        finally:
            server.shutdown()
            server.server_close()
    finally:
        web_relay_store._unlock_fd(fd)
        os.close(fd)


def test_relay_doctor_detects_orphaned_running_task_without_mutating(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FROSTBYTE_GEMINI_COOKIE", raising=False)
    rdir = tmp_path / "web_relay"
    now = time.time()
    web_relay_store.save_cookie(_VALID_COOKIE, base_dir=rdir)
    web_relay_store.save_state({"account_email": "u@example.com", "logged_in": True, "last_cdp_refresh_at": now}, base_dir=rdir)

    tdir = web_relay_store.tasks_dir_path(rdir)
    tpath = tdir / "task_cafe1234abcd.json"
    tpath.write_text(
        json.dumps({
            "task_id": "task_cafe1234abcd",
            "relay_id": "ws_123",
            "status": "running",
            "created_at": "2020-01-01T00:00:00Z",
            "updated_at": "2020-01-01T00:00:00Z",
        }),
        encoding="utf-8",
    )

    server, port = _start_mock_cdp_server()
    try:
        report = relay_doctor.build_relay_doctor_report(
            base_dir=rdir,
            cdp_port=port,
            stale_task_seconds=60.0,
            now_ts=now,
        )
    finally:
        server.shutdown()
        server.server_close()

    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["tasks"]["severity"] == "warning"
    assert by_name["tasks"]["details"]["orphaned"][0]["task_id"] == "task_cafe1234abcd"
    # Verify read-only: task file must NOT be reaped to 'failed'
    persisted = json.loads(tpath.read_text(encoding="utf-8"))
    assert persisted["status"] == "running"


def test_cli_relay_doctor_json_and_text_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FROSTBYTE_GEMINI_COOKIE", raising=False)
    rdir = tmp_path / "web_relay"
    now = time.time()
    web_relay_store.save_cookie(_VALID_COOKIE, base_dir=rdir)
    web_relay_store.save_state({"account_email": "cli@example.com", "logged_in": True, "last_cdp_refresh_at": now}, base_dir=rdir)

    server, port = _start_mock_cdp_server()
    try:
        rc_ok = cli.main(["relay-doctor", "--web-relay-dir", str(rdir), "--cdp-port", str(port), "--json"])
        out_ok = capsys.readouterr().out
        parsed = json.loads(out_ok)
        assert rc_ok == 0
        assert parsed["overall_severity"] == "ok"
        assert parsed["exit_code"] == 0
    finally:
        server.shutdown()
        server.server_close()

    # Unreachable CDP -> warning -> exit code 1, text mode
    rc_warn = cli.main(["relay-doctor", "--web-relay-dir", str(rdir), "--cdp-port", "1", "--timeout", "0.2"])
    out_warn = capsys.readouterr().out
    assert rc_warn == 1
    assert "FrostByte Web Relay Doctor [WARNING]" in out_warn
    assert "[WARN] cdp:" in out_warn
    assert "Action:" in out_warn


def test_relay_doctor_invalid_cookie_contents_critical(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FROSTBYTE_GEMINI_COOKIE", raising=False)
    rdir = tmp_path / "web_relay"
    now = time.time()
    web_relay_store.save_cookie("foo=bar; hello=world", base_dir=rdir)
    web_relay_store.save_state({"account_email": "bad@example.com", "logged_in": True, "last_cdp_refresh_at": now}, base_dir=rdir)

    server, port = _start_mock_cdp_server()
    try:
        report = relay_doctor.build_relay_doctor_report(base_dir=rdir, cdp_port=port, now_ts=now)
    finally:
        server.shutdown()
        server.server_close()

    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["cookie"]["severity"] == "critical"
    assert by_name["cookie"]["details"]["freshness"] == "invalid"
    assert report["exit_code"] == 2

