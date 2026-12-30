from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from frostbyte import mcp_server, runner
from frostbyte.cache import CommandCache
from frostbyte.config import Config
from frostbyte.thrash_guard import (
    ThrashDecision, append_nudge_within_budget, check_thrash, normalize_command,
    normalize_output_for_hash, record_thrash_success, reset_thrash_scope,
)


@pytest.fixture(name="observe")
def observation_fixture(tmp_path):
    def call(command="test", output="result", exit_code=0, **overrides):
        options = dict(tool_name="cmd", session_id="session", cwd=str(tmp_path), now=100)
        return check_thrash(db_path=tmp_path / "guard.db", command=command, output=output,
                            exit_code=exit_code, **(options | overrides))
    return call


@pytest.mark.parametrize("rc", [0, 1])
def test_identical_output_cooldown_and_material_change(observe, rc):
    results = [observe(exit_code=rc) for _ in range(5)]
    assert [item.kind for item in results] == ["", "", "identical_output", "", "identical_output"]
    assert [item.streak for item in results if item.nudge] == [3, 5]
    assert ("failing" if rc else "reuse") in results[2].nudge
    assert not observe(output="real change", exit_code=rc).nudge


def test_normalizes_metadata_but_not_progress(observe):
    def text(ms, src, seconds, count=1, line=20):
        return f"[fb_diagnose FAIL | {ms}ms | raw=42 B | source_id={src}]\r\nfile.py:{line}\r\n{count} failed in {seconds}s\r\n"
    first = text(123, 101, "0.42")
    assert normalize_output_for_hash(first) == normalize_output_for_hash(text(987, 202, "1.15"))
    assert not observe(output=first).nudge
    assert not observe(output=text(987, 202, "1.15")).nudge
    assert observe(output=first).kind == "identical_output"
    assert not observe(output=text(123, 101, "0.42", count=2)).nudge
    assert not observe(output=text(123, 101, "0.42", count=2, line=21)).nudge
    assert normalize_output_for_hash("progress in 12s") != normalize_output_for_hash("progress in 13s")
    assert normalize_output_for_hash("\x1b[31merror\x1b[0m  \r\n") == "error"


def test_burn_shares_shell_key_and_success_resets(observe):
    assert not observe(" test ", "failure 1", 1, tool_name="run_command").nudge
    assert not observe("test", "failure 2", 2, tool_name="fb_diagnose").nudge
    assert observe("test", "failure 3", 3).kind == "burn_fail"
    assert not observe("test", "pass", 0).nudge
    assert not observe("test", "failure 4", 1).nudge
    assert not observe("test", "failure 5", 1).nudge
    assert observe("test", "failure 6", 1).kind == "burn_fail"


def test_cascade_recovers_after_success_and_reset(observe, tmp_path):
    for name in ("one", "two"):
        assert not observe(name, exit_code=1).nudge
    assert observe("three", exit_code=1).kind == "cascade_fail"
    record_thrash_success(tmp_path / "guard.db", session_id="session", cwd=str(tmp_path), now=100)
    assert not observe("four", exit_code=1).nudge
    assert not observe("five", exit_code=1).nudge
    assert observe("six", exit_code=1).kind == "cascade_fail"
    reset_thrash_scope(tmp_path / "guard.db", session_id="session", cwd=str(tmp_path))
    assert not observe("seven", exit_code=1).nudge


@pytest.mark.parametrize("template", ["python <<'EOF'\n{}\nEOF", "@'\r\n{}\r\n'@ | tool", '@"\n{}\n"@ | tool'])
def test_inline_body_normalization(template):
    assert normalize_command("cmd", template.format("first")) == normalize_command("fb_diagnose", template.format("second"))
    assert normalize_command("cmd", "   ") == ""


def test_staleness_and_isolation(observe, tmp_path):
    assert not observe().nudge
    assert not observe().nudge
    assert not observe(session_id="other").nudge
    assert not observe(cwd=str(tmp_path / "other")).nudge
    assert not observe(now=1910).nudge
    assert not observe(now=1911).nudge
    assert observe(now=1912).kind == "identical_output"


def test_persistence_only_accepts_hashes(observe, tmp_path):
    marker = "synthetic-credential-marker-001"
    for _ in range(3):
        decision = observe(command=f"test {marker}", output=f"Authorization: Bearer {marker}",
                           output_hash=marker, exit_code=1)
    assert decision.nudge and marker not in decision.nudge
    for file in tmp_path.glob("guard.db*"):
        assert marker.encode() not in file.read_bytes()
    with closing(sqlite3.connect(tmp_path / "guard.db")) as conn:
        hashes = conn.execute("SELECT scope_key, cmd_hash, output_hash FROM cmd_streaks").fetchone()
    assert all(len(item) == 64 and int(item, 16) >= 0 for item in hashes)


def test_budget_and_fail_open(tmp_path):
    nudge = "[frostbyte thrash-guard: reuse prior output]"
    body = "\U0001f30b\u4e2dEND"
    full = body + "\n" + nudge
    size = len(full.encode())
    for limit in (0, 1, 7, size - 1):
        assert append_nudge_within_budget(body, nudge, max_bytes=limit) == body
    assert append_nudge_within_budget(body, nudge, max_bytes=size) == full
    assert append_nudge_within_budget("", nudge, max_bytes=1) == ""
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not sqlite")
    for unusable in (tmp_path, corrupt):
        assert check_thrash(db_path=unusable, tool_name="cmd", command="test", output="data", exit_code=1) == ThrashDecision(None, "", 0)


@pytest.mark.parametrize("fresh", [False, True])
def test_runner_nudge_not_cached(tmp_path, monkeypatch, fresh):
    runs = []

    def raw(command, **kwargs):
        runs.append(command)
        return 0, "## main"

    monkeypatch.setattr(runner, "execute_raw_command", raw)
    cfg = Config(data_dir=tmp_path / "data")
    cwd = str(tmp_path)
    results = [runner.run_wrapped_command("git status -sb", config=cfg, cwd=cwd, session_id="one", fresh=fresh) for _ in range(4)]
    assert [rc for rc, _ in results] == [0] * 4
    assert ["thrash-guard" in output for _, output in results] == [False, False, True, False]
    assert len(runs) == (4 if fresh else 1)
    entry = CommandCache(cfg.cache_dir, ttl_seconds=cfg.cache_ttl_seconds).get("git status -sb", cwd)
    assert entry is not None and "thrash-guard" not in entry.output


def _call(cfg, name, **arguments):
    response = mcp_server.handle_mcp_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}, cfg,
    )
    assert response is not None and "error" not in response, response
    result = response["result"]
    return result, result["content"][0]["text"]


@pytest.fixture
def mcp_context(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FROSTBYTE_SESSION_ID", "thrash-test")
    monkeypatch.setattr(mcp_server, "default_read_tracker", mcp_server.ReadTracker())
    return Config(data_dir=tmp_path / "data")


@pytest.mark.parametrize("size,budget,visible", [(512, 512, True), (1300, 512, False), (512, 800, True)])
def test_diagnose_evidence_matches_response(mcp_context, tmp_path, monkeypatch, size, budget, visible):
    evidence = tmp_path / "sample.py"
    evidence.write_text("x = 0\ny = 1\n", encoding="utf-8")
    head, tail = "[fb_diagnose FAIL]\n", "\n### sample.py:1-2\n1: x = 0\n2: y = 1\n"
    text = head + "x" * (size - len(head) - len(tail)) + tail

    def diagnose(command, *, telemetry, **kwargs):
        telemetry.update(exit_code=1, raw_bytes=size, out_bytes=size)
        return text

    monkeypatch.setattr(mcp_server, "diagnose_command", diagnose)
    results = [_call(mcp_context, "fb_diagnose", command="test", max_bytes=budget)[1] for _ in range(3)]
    body = mcp_server.cap_utf8_bytes(text, max_bytes=budget)
    assert results[:2] == [body, body]
    if budget == 800:
        assert results[2].startswith(body + "\n[frostbyte thrash-guard:")
    else:
        assert results[2] == body
    assert len(results[2].encode()) <= budget
    permission = mcp_server.default_read_tracker.check_edit(evidence, display_path="sample.py", target_start=1, target_end=2, require_raw_read=True)
    assert (permission is None) == visible == (tail in results[2])
    with closing(sqlite3.connect(mcp_context.context_db_path)) as conn:
        rows = conn.execute("SELECT outcome, reason FROM dna_metrics WHERE dna_name='thrash_guard'").fetchall()
    assert rows == [("applied" if budget == 800 else "skipped", "identical_output")]


@pytest.mark.parametrize("same", [True, False])
def test_runner_and_real_diagnose_share_streak(mcp_context, tmp_path, monkeypatch, same):
    command = 'python -c "print(123); raise SystemExit(1)"'
    outputs = iter(["123\n", "123\n"] if same else ["different 1\n", "different 2\n"])
    monkeypatch.setattr(runner, "execute_raw_command", lambda *args, **kwargs: (1, next(outputs)))
    for _ in range(2):
        rc, text = runner.run_wrapped_command(command, config=mcp_context, cwd=str(tmp_path), session_id="thrash-test", fresh=True)
        assert rc == 1 and "thrash-guard" not in text
    _, text = _call(mcp_context, "fb_diagnose", command=command)
    assert "123" in text
    assert ("identical failing output 3x" if same else "same command failed 3x") in text


def test_edit_failures_and_successful_verify_reset(mcp_context, tmp_path, monkeypatch):
    command = "verify command"
    outcome = {"applied": 1, "files": ["sample.py"], "verify": {"exit_code": 1, "output": "failure 3"}}
    monkeypatch.setattr(mcp_server, "apply_edits", lambda *args, **kwargs: outcome)
    arguments = dict(edits=[{"path": "sample.py", "target": "x", "replacement": "y"}], verify=command)

    def fail(output):
        return check_thrash(db_path=mcp_context.thrash_guard_db_path, tool_name="cmd", command=command,
                            output=output, exit_code=1, session_id="thrash-test", cwd=str(tmp_path))

    assert not fail("failure 1").nudge
    assert not fail("failure 2").nudge
    assert "same command failed 3x" in _call(mcp_context, "fb_apply_edits", **arguments)[1]
    outcome["verify"] = {"exit_code": 0, "output": "pass"}
    for _ in range(3):
        _, text = _call(mcp_context, "fb_apply_edits", **arguments)
        assert "Applied 1 edit(s)" in text and "thrash-guard" not in text
    assert not fail("failure 4").nudge
    assert not fail("failure 5").nudge
    assert fail("failure 6").kind == "burn_fail"
    outcome["error"] = "edit failed"
    error_results = [_call(mcp_context, "fb_apply_edits", edits=arguments["edits"]) for _ in range(3)]
    assert all(result.get("isError") for result, _ in error_results)
    assert ["thrash-guard" in text for _, text in error_results] == [False, True, False]
    assert "5 consecutive failing" in error_results[1][1]


def test_config_toggle(tmp_path, monkeypatch):
    monkeypatch.setenv("FROSTBYTE_THRASH_GUARD", "0")
    monkeypatch.setenv("FROSTBYTE_THRASH_GUARD_THRESHOLD", "1")
    monkeypatch.setattr("frostbyte.config.default_data_dir", lambda: tmp_path)
    monkeypatch.setattr(runner, "execute_raw_command", lambda *args, **kwargs: (0, "same"))
    cfg = Config.from_env()
    assert not cfg.thrash_guard_enabled and cfg.thrash_guard_threshold == 2
    for _ in range(3):
        assert "thrash-guard" not in runner.run_wrapped_command("test", config=cfg, cwd=str(tmp_path), fresh=True)[1]
    assert not cfg.thrash_guard_db_path.exists()


def test_shared_cooldown_and_exit_class(observe):
    kinds = [observe(output=c, exit_code=1).kind for c in "xyyyzzz"]
    assert kinds == ["", "", "burn_fail", "", "burn_fail", "", "identical_output"]
    assert all(not observe(command="mixed", output="", exit_code=i % 2).nudge for i in range(7))
    assert normalize_command("cmd", 'echo "a  b"') != normalize_command("cmd", 'echo "a b"')


def test_hex_marker_never_persisted_including_live_wal(observe, tmp_path):
    marker = "a1" * 32
    observe()
    db = tmp_path / "guard.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("BEGIN"); conn.execute("SELECT * FROM cmd_streaks").fetchall()
        outcomes = [observe(command=marker, output=marker, output_hash=marker) for _ in range(3)]
        assert outcomes[-1].kind == "identical_output" and marker not in outcomes[-1].nudge
        files = list(tmp_path.glob("guard.db*"))
        assert {f.name for f in files} == {"guard.db", "guard.db-wal", "guard.db-shm"}
        assert all(marker.encode() not in f.read_bytes() for f in files)
    assert marker.encode() not in db.read_bytes()


def test_cache_and_fresh_share_raw_digest(mcp_context, tmp_path, monkeypatch):
    raw = "\n".join(f"line {i}: repeated error context" for i in range(3000))
    runs = []
    def execute(*args, **kwargs):
        runs.append(1)
        return 0, raw
    monkeypatch.setattr(runner, "execute_raw_command", execute)
    cmd = "git status -sb"
    texts = [runner.run_wrapped_command(cmd, config=mcp_context, fresh=fresh, cwd=str(tmp_path))[1]
             for fresh in (False, False, False, False, True, True, True)]
    assert len(runs) == 4 and len(texts[0]) < len(raw)
    assert [i+1 for i,t in enumerate(texts) if "thrash-guard" in t] == [3,5,7]
    entry = CommandCache(mcp_context.cache_dir).get(cmd, str(tmp_path))
    assert entry.raw_output_hash and "thrash-guard" not in entry.output


@pytest.mark.parametrize("batch", [False, True])
def test_real_edit_success_and_preview_do_not_poison_state(mcp_context, tmp_path, batch):
    f = tmp_path / "sample.txt"
    f.write_text("apple\n")
    def edit(old, new, **opts):
        _call(mcp_context, "fb_read_slices", requests=[dict(path=f.name,start_line=1,end_line=1)])
        args = (dict(batch_replace=dict(path=f.name,needle=old,repl=new,expected_count=1)) if batch else
                dict(edits=[dict(path=f.name,target=old,replacement=new)]))
        return _call(mcp_context, "fb_apply_edits", **args, **opts)[1]
    for _ in range(3):
        assert "thrash-guard" not in edit("missing", "y", dry_run=True)
    assert not mcp_context.thrash_guard_db_path.exists()
    for _ in range(2):
        assert "thrash-guard" not in edit("missing", "y")
    for a,b in [("apple","melon"),("melon","lime"),("lime","pear")]:
        assert "thrash-guard" not in edit(a,b) and f.read_text().strip() == b
    assert "thrash-guard" not in edit("missing","y")
    cmd = 'python -c "print(123);raise SystemExit(1)"'
    assert "rolled back" in edit("pear","x",verify=cmd, rollback_on_verify_fail=True) and f.read_text().strip() == "pear"
    # A different validation failure can generate a cascade advisory before this
    # sequence. Isolate the verify/diagnose contract from that scope cooldown.
    reset_thrash_scope(mcp_context.thrash_guard_db_path, session_id="thrash-test", cwd=str(tmp_path))
    assert "rolled back" in edit("pear","x",verify=cmd, rollback_on_verify_fail=True)
    _call(mcp_context, "fb_diagnose", command=cmd)
    assert "identical failing output 3x" in _call(mcp_context, "fb_diagnose", command=cmd)[1]


def test_edit_nudge_never_evicts_tail(mcp_context, monkeypatch):
    error = "E" * 8700 + "TAIL_EVIDENCE"
    monkeypatch.setattr(mcp_server, "apply_edits", lambda *a, **kw: {"error": error})
    args = dict(edits=[dict(path="file.txt",target="a",replacement="b")])
    assert [_call(mcp_context,"fb_apply_edits",**args)[1] for _ in range(3)] == [error] * 3
