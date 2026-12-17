from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path

from frostbyte import cli, collab_blackboard, dashboard, relay_health, web_relay_client
from frostbyte.config import Config


def test_relay_health_side_effect_free_and_zero_network_calls(tmp_path: Path, monkeypatch) -> None:
    missing_relay = tmp_path / "missing_relay"
    missing_collab = tmp_path / "missing_collab"

    def _boom(*_a, **_kw):
        raise AssertionError("network probe must not be called")

    monkeypatch.setattr(web_relay_client, "_sidecar_health", _boom)
    monkeypatch.setattr(web_relay_client, "_SIDECAR_HEALTH_CACHE", {})

    status = relay_health.get_relay_health_status(
        relay_dir=missing_relay,
        collab_dir=missing_collab,
        now_ts=1000.0,
    )

    assert status["ok"] is True
    assert not missing_relay.exists()
    assert not missing_collab.exists()
    assert web_relay_client._SIDECAR_HEALTH_CACHE == {}
    assert status["sidecar"]["reachable"] is None
    assert status["sidecar"]["cache_age_sec"] is None
    assert status["sidecar"]["cached"] is False
    assert status["relay"]["logged_in"] is False
    assert status["last_expansion"]["outcome"] == "none"
    assert status["debate_gates"] == []


def test_relay_health_reports_sidecar_cache_age_login_expansion_and_gates(tmp_path: Path, monkeypatch) -> None:
    rdir = tmp_path / "web_relay"
    cdir = tmp_path / "collab"
    (rdir / "accounts" / "default").mkdir(parents=True)
    cdir.mkdir(parents=True)

    (rdir / "accounts.json").write_text(
        json.dumps({"active_account_id": "default", "global": {"sidecar_url": "http://127.0.0.1:18081"}}),
        encoding="utf-8",
    )
    (rdir / "accounts" / "default" / "state.json").write_text(
        json.dumps({"logged_in": True, "last_error": ""}),
        encoding="utf-8",
    )

    monkeypatch.setenv("FROSTBYTE_RELAY_TRANSPORT", "sidecar")
    monkeypatch.setenv("FROSTBYTE_DEBATE_REQUIRE_CHALLENGE", "1")
    monkeypatch.setenv("FROSTBYTE_DEBATE_REQUIRE_REVISE", "1")
    monkeypatch.setattr(
        web_relay_client,
        "_SIDECAR_HEALTH_CACHE",
        {"http://127.0.0.1:18081": (995.5, True)},
    )

    # 1. Board with expansion error + converged debate
    b1 = {
        **collab_blackboard._empty_board("sess-converged"),
        "plan_hash": "h1",
        "plan_consensus": "approved",
        "debate_status": "converged",
        "helper_plan_vote": "agree",
        "reviewer_plan_vote": "agree",
        "executor_plan_vote": "agree",
        "debate_actor_stance": {"main": "accept"},
        "debate_actor_confidence": {"helper": 0.9, "web_relay": 0.9, "main": 0.9},
        "debate_objections_raised": 1,
        "debate_revise_count": 1,
        "debate_verification": {"commands": ["pytest -q"]},
        "plan_debate_log": [{"stance": "propose"}],
        "expansion_state": "done",
        "expansion_last_error": "RuntimeError: sidecar timeout",
        "expansion_report": "Expansion review could not complete",
        "expansion_round": 1,
    }
    # 2. Board with no_challenge
    b2 = {
        **collab_blackboard._empty_board("sess-no-chal"),
        "plan_hash": "h2",
        "helper_plan_vote": "agree",
        "reviewer_plan_vote": "agree",
        "executor_plan_vote": "agree",
        "debate_actor_stance": {"main": "accept"},
        "debate_objections_raised": 0,
        "plan_debate_log": [{"stance": "propose"}],
    }
    # 3. Board with no_evolution
    b3 = {
        **collab_blackboard._empty_board("sess-no-evo"),
        "plan_hash": "h3",
        "helper_plan_vote": "agree",
        "reviewer_plan_vote": "agree",
        "executor_plan_vote": "agree",
        "debate_actor_stance": {"main": "accept"},
        "debate_actor_confidence": {"helper": 0.9, "web_relay": 0.9, "main": 0.9},
        "debate_objections_raised": 1,
        "debate_revise_count": 0,
        "plan_debate_log": [{"stance": "counter"}],
    }
    # 4. Board with contract_unconfirmed
    b4 = {
        **collab_blackboard._empty_board("sess-contract"),
        "plan_hash": "h4",
        "helper_plan_vote": "agree",
        "reviewer_plan_vote": "agree",
        "executor_plan_vote": "agree",
        "debate_actor_stance": {"main": "accept"},
        "debate_agreed_contract": [{"name": "--json"}],
        "debate_contract_signoffs": {"helper": ["--json"], "web_relay": [], "main": ["--json"]},
        "plan_debate_log": [{"stance": "propose"}],
    }

    for idx, (name, board) in enumerate(
        [
            ("sess-converged.json", b1),
            ("sess-no-chal.json", b2),
            ("sess-no-evo.json", b3),
            ("sess-contract.json", b4),
        ]
    ):
        p = cdir / name
        p.write_text(json.dumps(board), encoding="utf-8")
        # Ensure deterministic mtime ordering (sess-converged newest)
        os.utime(p, (1000.0 - idx * 10, 1000.0 - idx * 10))

    st = relay_health.get_relay_health_status(
        relay_dir=rdir,
        collab_dir=cdir,
        last_n=4,
        now_ts=1000.0,
    )

    assert st["transport_mode"] == "sidecar"
    assert st["sidecar"]["reachable"] is True
    assert st["sidecar"]["cache_age_sec"] == 4.5
    assert st["sidecar"]["cache_fresh"] is True
    assert st["relay"]["logged_in"] is True
    assert st["last_expansion"]["outcome"] == "error"
    assert "sidecar timeout" in st["last_expansion"]["reason"]
    gates_by_sid = {g["session_key"]: g["gate"] for g in st["debate_gates"]}
    assert gates_by_sid == {
        "sess-converged": "converged",
        "sess-no-chal": "no_challenge",
        "sess-no-evo": "no_evolution",
        "sess-contract": "contract_unconfirmed",
    }


def test_dashboard_and_cli_expose_relay_health(tmp_path: Path, monkeypatch, capsys) -> None:
    ddir = tmp_path / "data"
    ddir.mkdir()
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(ddir / "collab"))

    html = dashboard.render_dashboard_html()
    assert "wr-relay-health-panel" in html
    assert "wr-rh-gates" in html

    cfg = Config(data_dir=ddir)
    payload = dashboard._collect_web_relay_status(cfg)
    assert "relay_health" in payload
    assert payload["relay_health"]["ok"] is True

    rc = cli.main(["relay-health", "--data-dir", str(ddir), "--json", "--timeout-sec", "1.5"])
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["ok"] is True
    assert rc == parsed["exit_code"]
