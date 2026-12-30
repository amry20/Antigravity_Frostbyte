"""Tests for Tahap 1 Prompt Improvement (`frostbyte.prompt_improve`)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from frostbyte.config import Config
from frostbyte.context_store import ContextStore
from frostbyte.dashboard import make_handler
from frostbyte.epoch_memory import extract_structured_memory
from frostbyte.prompt_improve import (
    REPORT_FORMAT,
    call_prompt_slot_fill_helper,
    classify_prompt,
    format_side_by_side,
    improve_prompt,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

# 10 representative historical short user prompts from this repo's work
HISTORICAL_10_PROMPTS = [
    "Perbaiki bug backoff 401 di src/frostbyte/mitm_pipeline.py, jangan ubah model default.",
    "Audit dashboard cache resilience, jangan sentuh gemini-web2api/.",
    "Tambah opsi gemini-3.5-flash-lite di dropdown UI src/frostbyte/static/dashboard.html tanpa mengubah default.",
    "Cek log debug.jsonl untuk payload > 2048 byte, jangan baca kredensial.",
    "Rapikan test regresi tests/test_epoch_memory.py, pastikan 48 test tetap lulus.",
    "Investigasi penyebab 401 di /v1internal:generateContent tanpa probe beruntun.",
    "Update MEMORY.md setelah perbaikan selesai, jangan simpan token atau rahasia.",
    "Bangun CLI frostbyte prompt untuk merapikan prompt pendek, fail-open bila helper gagal.",
    "Perbaiki typo ringan di src/frostbyte/epoch_memory.py, jangan hapus gate verifikasi.",
    "Verifikasi cache hit sesudah restart, dilarang restart proxy otomatis tanpa izin.",
]


def test_classify_prompt_modes() -> None:
    assert classify_prompt("ya").action == "skip_short_continuation"
    assert classify_prompt("commit").action == "skip_short_continuation"
    assert classify_prompt("lanjut").action == "skip_short_continuation"
    assert classify_prompt("mending tambah pilihan 3.5 flash lite aja gak sih?").action == "skip_pure_question"
    assert classify_prompt("apa bedanya compact dan prune?").action == "skip_pure_question"
    assert classify_prompt("tolong cek token sk-1234567890abcdef1234567890abcdef").action == "flagged_secret"
    assert classify_prompt("jalankan git reset --hard sekarang").action == "flagged_destructive"
    assert classify_prompt("rm -rf /tmp/foo dan bersihkan repo").action == "flagged_destructive"
    assert classify_prompt("Perbaiki backoff 401 di mitm_pipeline.py, jangan ubah default.").action == "improve"


def test_evidence_modes(tmp_path: Path) -> None:
    # 1. no_repo
    non_repo = tmp_path / "plain_dir"
    non_repo.mkdir()
    r_none = improve_prompt("Buat modul parser CSV baru dengan test.", cwd=non_repo, use_helper=False)
    assert r_none.evidence_mode == "no_repo"
    assert "Fakta project: kosong" in r_none.improved
    assert "tanpa asumsi repo" in r_none.improved
    assert "repositori" not in r_none.improved.lower()

    # 2. repo_no_memory
    repo_no_mem = tmp_path / "repo_no_mem"
    repo_no_mem.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo_no_mem), check=True, capture_output=True)
    r_no_mem = improve_prompt("Tambahkan validasi input di app.py tanpa ubah API.", cwd=repo_no_mem, use_helper=False)
    assert r_no_mem.evidence_mode == "repo_no_memory"
    assert "MEMORY.md: tidak ditemukan" in r_no_mem.improved

    # 3. repo_with_memory + epoch memory
    store = ContextStore(tmp_path / "context.db")
    store.save_epoch_memory("s1", extract_structured_memory("## DECISIONS\n- Use ProxyHandler({}) for helpers\n"))
    r_full = improve_prompt(
        "Perbaiki bug timeout helper ProxyHandler di src/frostbyte/mitm_pipeline.py tanpa menyentuh gemini-web2api/.",
        cwd=REPO_ROOT,
        context_db_path=tmp_path / "context.db",
        sid="s1",
        use_helper=False,
    )
    assert r_full.evidence_mode == "repo_with_memory"
    assert "ProxyHandler" in r_full.improved
    assert REPORT_FORMAT in r_full.improved


def test_grounding_gate_rejects_fabricated_facts() -> None:
    def _hallucinating_helper(_p: str) -> dict:
        return {
            "text": json.dumps({
                "tujuan": "Perbaiki backoff 401 di mitm_pipeline.py",
                "konteks": [
                    "Commit deadbeef1234 menyebutkan perbaikan di src/frostbyte/palsu_banget.py dengan 999999 token.",
                    "Perubahan terkait mitm_pipeline.py.",
                ],
                "batasan": ["Jangan mengubah default tanpa bukti."],
                "tugas": ["Cek src/frostbyte/mitm_pipeline.py."],
                "bukti_lulus": ["Suite lulus."],
                "keraguan_typo": [],
            }),
            "prompt_tokens": 180,
            "output_tokens": 60,
            "latency_ms": 210,
        }

    res = improve_prompt(
        "Perbaiki backoff 401 di src/frostbyte/mitm_pipeline.py, jangan ubah default.",
        cwd=REPO_ROOT,
        slot_filler=_hallucinating_helper,
        use_helper=True,
    )
    assert res.status == "improved"
    assert res.helper_used is True
    assert res.metrics["rejected"] >= 1
    assert "deadbeef1234" not in res.improved
    assert "palsu_banget.py" not in res.improved
    assert "999999" not in res.improved
    assert res.missing_negations == []
    assert res.missing_numbers == []
    assert res.missing_paths == []


def test_typo_handling_light_vs_ambiguous() -> None:
    res = improve_prompt(
        "prbaiki bug yg ada di src/frostbyte/tidak_ada_file_xyz.py jgn ubah angka 42.",
        cwd=REPO_ROOT,
        use_helper=False,
    )
    assert "perbaiki" in res.slots["tujuan"].lower()
    assert res.typo_warnings
    assert any("tidak_ada_file_xyz.py" in w for w in res.typo_warnings)
    assert any("jgn" in w.lower() for w in res.typo_warnings)
    assert res.missing_numbers == []


def test_fail_open_when_helper_fails() -> None:
    raw = "Perbaiki bug cache di src/frostbyte/mitm_pipeline.py tanpa ubah prefix."

    def _boom(_p: str) -> str:
        raise RuntimeError("helper offline")

    res = improve_prompt(raw, cwd=REPO_ROOT, slot_filler=_boom, use_helper=True)
    assert res.status == "fallback"
    assert res.helper_used is False
    assert res.improved == raw
    assert "RuntimeError" in res.metrics["helper_error"]


def test_helper_transport_bypasses_proxy_and_records_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    recorded: list[dict] = []

    class _FakeResp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, req, timeout=10.0):
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["data"] = req.data
            return _FakeResp(json.dumps({
                "response": {
                    "candidates": [{"content": {"parts": [{"text": "{}"}]}}],
                    "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 20},
                }
            }).encode("utf-8"))

    def _fake_build_opener(*handlers):
        captured["handlers"] = handlers
        return _FakeOpener()

    monkeypatch.setattr(urllib.request, "build_opener", _fake_build_opener)
    out = call_prompt_slot_fill_helper(
        "format prompt",
        upstream_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
        headers={
            "authorization": "Bearer dummy",
            "x-client-meta": "kept",
            "content-length": "999999",
            "connection": "keep-alive",
        },
        wrapper_template={"project": "p1", "contents": [{"text": "X" * 100_000}]},
        model="gemini-3.5-flash-lite",
        record_usage=recorded.append,
    )
    assert any(isinstance(h, urllib.request.ProxyHandler) and h.proxies == {} for h in captured["handlers"])
    hdrs = captured["headers"]
    assert hdrs["x-client-meta"] == "kept"
    assert "content-length" not in hdrs
    assert "connection" not in hdrs
    assert len(captured["data"]) < 2048
    assert out["prompt_tokens"] == 90
    assert out["output_tokens"] == 20
    assert recorded and recorded[0]["is_helper"] is True and recorded[0]["turn_kind"] == "prompt_improve"

    # Verify HTTPError 401 is also recorded without headers/body
    class _FailOpener:
        def open(self, req, timeout=10.0):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", None, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: _FailOpener())
    with pytest.raises(urllib.error.HTTPError):
        call_prompt_slot_fill_helper(
            "format prompt",
            upstream_url="https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent",
            headers={"authorization": "Bearer dummy"},
            wrapper_template={"project": "p1"},
            model="gemini-3.5-flash-lite",
            record_usage=recorded.append,
        )
    assert recorded[-1]["status_code"] == 401


def test_cli_prompt_command_json_and_side_by_side() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "frostbyte.cli", "prompt", "Perbaiki bug 401 di mitm_pipeline.py, jangan ubah model default.", "--no-helper", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["status"] == "improved"
    assert data["missing_negations"] == []
    assert data["missing_numbers"] == []
    assert REPORT_FORMAT in data["improved"]

    # Side-by-side formatting smoke
    res = improve_prompt("Perbaiki bug 401 tanpa ubah default.", cwd=REPO_ROOT, use_helper=False)
    rendered = format_side_by_side(res, width=100)
    assert "PROMPT ASLI" in rendered
    assert "HASIL IMPROVEMENT" in rendered


def test_dashboard_prompt_improve_endpoint_and_composer_tab(tmp_path: Path) -> None:
    cfg = Config(data_dir=tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_port=0))
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/prompt-improve",
            data=json.dumps({
                "prompt": "Perbaiki typo di src/frostbyte/cli.py tanpa ubah flag lama.",
                "cwd": str(REPO_ROOT),
                "use_helper": False,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["status"] == "improved"
        assert data["missing_negations"] == []

        # Head-Shot Log tab replaced Composer in dashboard HTML (while backend /api/prompt-improve remains dormant)
        html = (REPO_ROOT / "src" / "frostbyte" / "static" / "dashboard.html").read_text(encoding="utf-8")
        assert 'data-tab="headshot"' in html
        assert 'id="sec-headshot"' in html
        assert 'id="headshot-log-list"' in html
        assert 'id="headshot-log-detail"' in html
        assert "loadHeadshotLog" in html
        assert "selectHeadshotLog" in html
        assert 'data-tab="composer"' not in html
        assert 'id="sec-composer"' not in html
        # GET /api/prompt-improve/log must return the entry just created
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/prompt-improve/log?limit=10", timeout=10) as resp:
            log_data = json.loads(resp.read().decode("utf-8"))
        assert log_data["ok"] is True
        assert len(log_data["items"]) >= 1
        assert log_data["items"][0]["mode"] == "composer"
        assert "improved" in log_data["items"][0]
    finally:
        server.shutdown()
        server.server_close()


def test_rejection_meta_logs_reason_without_sensitive_item_text() -> None:
    from frostbyte.prompt_improve import summarize_rejection_meta

    def _helper_with_incomplete_and_ungrounded(_p: str) -> dict:
        return {
            "text": json.dumps({
                "tujuan": "Perbaiki masalah boros token",
                "konteks": [],
                "batasan": [],
                "tugas": [
                    "Cek penggunaan token di usage.jsonl tanpa titik",
                    "Cek file:",
                    "Buka file rahasia_internal_xyz.py dengan 999999 token.",
                ],
                "bukti_lulus": [],
                "keraguan_typo": [],
            }),
            "prompt_tokens": 100,
            "output_tokens": 40,
            "latency_ms": 110,
        }

    res = improve_prompt(
        "Perbaiki masalah boros token",
        cwd=REPO_ROOT,
        slot_filler=_helper_with_incomplete_and_ungrounded,
        use_helper=True,
    )
    meta = summarize_rejection_meta(res.rejected_items)
    assert len(meta) == 2
    reasons = [m["reason"] for m in meta]
    assert any(r.startswith("fragment:") for r in reasons)
    assert any(r.startswith("fabricated_ref:") for r in reasons)
    # Valid action step without trailing period is now accepted
    assert "Cek penggunaan token di usage.jsonl tanpa titik" in res.improved
    # Metadata summary must never contain raw rejected item content
    meta_dump = json.dumps(meta)
    assert "rahasia_internal_xyz.py" not in meta_dump
    assert "999999" not in meta_dump


def test_mitm_prompt_improve_uses_flash_lite_and_backoff_on_401(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import frostbyte.prompt_improve as pi
    from frostbyte.mitm_pipeline import MitmPipeline

    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "prefix")
    monkeypatch.delenv("FROSTBYTE_PROMPT_IMPROVE_MODEL", raising=False)
    seen_models: list[str] = []

    def _fail_401(*args, **kwargs):
        seen_models.append(str(kwargs.get("model") or ""))
        raise urllib.error.HTTPError(
            "https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent",
            401,
            "Unauthorized",
            None,
            io.BytesIO(b""),
        )

    monkeypatch.setattr(pi, "call_prompt_polish_helper", _fail_401)
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    # Even when compact_llm_model is gemini-3-flash, prompt_improve must default to gemini-3.5-flash-lite
    pipe.compact_llm_model = "gemini-3-flash"

    c1 = [{"role": "user", "parts": [{"text": "++ perbaki masalah cache pertama"}]}]
    assert pipe._apply_prompt_improve_supplement(
        c1,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s_backoff",),
        fb_sid="fb_bo",
    ) is False
    assert seen_models == ["gemini-3.5-flash-lite"]
    assert len(c1[0]["parts"]) == 1  # fail-open: untouched

    # A second DIFFERENT ++ prompt inside the same scope must be held back by 900s cooldown
    c2 = [{"role": "user", "parts": [{"text": "++ perbaki masalah cache kedua"}]}]
    assert pipe._apply_prompt_improve_supplement(
        c2,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s_backoff",),
        fb_sid="fb_bo",
    ) is False
    assert len(seen_models) == 1  # no repeated upstream probe during backoff
    assert len(c2[0]["parts"]) == 1


def test_extract_prefix_trigger_handles_user_request_envelope() -> None:
    from frostbyte.prompt_improve import extract_prefix_trigger

    wrapped = (
        "<USER_REQUEST>\n"
        "++ perbaiki maslah boros token\n"
        "</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\n"
        "The current local time is: 2026-12-21T06:07:00+07:00.\n"
        "</ADDITIONAL_METADATA>"
    )
    has_p, body = extract_prefix_trigger(wrapped)
    assert has_p is True
    assert body == "perbaiki maslah boros token"

    plain_wrapped = (
        "<USER_REQUEST>\n"
        "perbaiki maslah boros token\n"
        "</USER_REQUEST>"
    )
    has_p2, body2 = extract_prefix_trigger(plain_wrapped)
    assert has_p2 is False
    assert body2 == "perbaiki maslah boros token"


def test_mitm_prompt_improve_skips_trailing_system_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import frostbyte.prompt_improve as pi
    from frostbyte.mitm_pipeline import MitmPipeline

    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "prefix")
    calls = {"n": 0}

    def _fake_helper(*args, **kwargs):
        calls["n"] += 1
        return {
            "text": json.dumps({
                "needs_polish": True,
                "polished": "Perbaiki masalah boros token.",
                "typo_fixes": ["maslah -> masalah"],
            }),
            "prompt_tokens": 120,
            "output_tokens": 30,
            "latency_ms": 140,
        }

    monkeypatch.setattr(pi, "call_prompt_polish_helper", _fake_helper)
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")

    contents = [
        {
            "role": "user",
            "parts": [{"text": "<USER_REQUEST>\n++ perbaiki maslah boros token\n</USER_REQUEST>\n<ADDITIONAL_METADATA></ADDITIONAL_METADATA>"}],
        },
        {
            "role": "user",
            "parts": [{"text": "The following is a <SYSTEM_MESSAGE> injected by PreInvocation hook."}],
        },
    ]
    changed = pipe._apply_prompt_improve_supplement(
        contents,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s_sysmsg",),
        fb_sid="fb_sysmsg",
    )
    assert changed is True
    assert calls["n"] == 1
    assert len(contents[0]["parts"]) == 2
    assert pi.PROMPT_IMPROVE_MARKER in contents[0]["parts"][1]["text"]
    assert len(contents[1]["parts"]) == 1  # trailing <SYSTEM_MESSAGE> untouched

    # Simulate proxy restart: fresh MitmPipeline instance MUST re-apply persisted
    # supplement to historical msg[0] with zero extra helper calls (prevents msg[i]_changed cache drop!).
    first_block = contents[0]["parts"][1]["text"]
    pipe_after_restart = MitmPipeline(mitm_dir=tmp_path / "mitm")
    contents_after_restart = [
        {
            "role": "user",
            "parts": [{"text": "<USER_REQUEST>\n++ perbaiki maslah boros token\n</USER_REQUEST>\n<ADDITIONAL_METADATA></ADDITIONAL_METADATA>"}],
        },
        {"role": "model", "parts": [{"text": "done"}]},
        {
            "role": "user",
            "parts": [{"text": "<USER_REQUEST>\nperbaiki msalh cache\n</USER_REQUEST>"}],
        },
    ]
    changed_r = pipe_after_restart._apply_prompt_improve_supplement(
        contents_after_restart,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s_sysmsg",),
        fb_sid="fb_sysmsg",
    )
    assert changed_r is True
    assert calls["n"] == 1  # zero extra helper call!
    assert len(contents_after_restart[0]["parts"]) == 2
    assert contents_after_restart[0]["parts"][1]["text"] == first_block
    assert len(contents_after_restart[2]["parts"]) == 1  # new plain prompt untouched


def test_historical_10_prompts_preserve_intent_and_prohibitions() -> None:
    assert len(HISTORICAL_10_PROMPTS) == 10
    for p in HISTORICAL_10_PROMPTS:
        res = improve_prompt(p, cwd=REPO_ROOT, use_helper=False)
        assert res.status == "improved", f"unexpected status for: {p}"
        assert f"> {p}" in res.improved, f"verbatim original missing for: {p}"
        assert res.missing_negations == [], f"lost negations {res.missing_negations} for: {p}"
        assert res.missing_numbers == [], f"lost numbers {res.missing_numbers} for: {p}"
        assert res.missing_paths == [], f"lost paths {res.missing_paths} for: {p}"
        assert REPORT_FORMAT in res.improved


def test_cache_prompt_returns_relevant_facts_no_fragments_and_specific_tasks() -> None:
    res = improve_prompt("perbaki masalah cache", cwd=REPO_ROOT, use_helper=False)
    assert res.status == "improved"
    assert "perbaiki masalah cache" in res.slots["tujuan"].lower()
    # Must contain actual per-model TTL cache facts from refreshed MEMORY.md
    low = res.improved.lower()
    assert "helium" in low and "180" in low
    assert "hydrogen" in low and "1800" in low
    assert "160000" in low
    assert "prune" in low
    assert "impas" in low or "breakeven" in low
    # Must NOT present uniform 270s as an active fact inside FAKTA TERBUKTI
    facts_text = "\n".join(res.slots["konteks"]).lower()
    assert "idle_sec=270" not in facts_text
    assert "270s" not in facts_text
    # Must NOT leak wrapped lowercase fragments from constraints
    assert "eksternal. Jangan sentuh" not in res.improved
    assert "perbaikan, nyatakan belum terbukti" not in res.improved
    assert "field wajib, format request" not in res.improved
    assert "pertama, hormati backoff" not in res.improved
    # Must NOT include prose slashes like drop/harga in target files / tasks
    tugas_text = "\n".join(res.slots["tugas"]).lower()
    assert "drop/harga" not in tugas_text
    assert "api/cache-resilience" not in tugas_text
    assert "270s" not in tugas_text
    # Tasks must be cache-specific (not generic 3-step template)
    assert "cache" in tugas_text and "usage.jsonl" in tugas_text


def test_stale_270s_memory_md_is_excluded_and_flagged(tmp_path: Path) -> None:
    from frostbyte.prompt_improve import improve_prompt as _imp

    repo = tmp_path / "stale_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    (repo / "MEMORY.md").write_text(
        "# Memory\n"
        "## Cache\n"
        "- Ambang default tetap FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC=270 untuk semua model.\n"
        "- **Ambang TTL per Model (`36c949e`)**: helium=180s dan hydrogen=1800s.\n",
        encoding="utf-8",
    )
    res = _imp("perbaki masalah cache", cwd=repo, use_helper=False)
    facts_text = "\n".join(res.slots["konteks"])
    assert "270" not in facts_text
    assert "helium=180s" in facts_text
    assert res.stale_warnings
    assert "CATATAN KESEGARAN MEMORY.md:" in res.improved
    assert any("270" in w for w in res.stale_warnings)


def test_accept_warns_when_decision_diff_missing_memory_md(tmp_path: Path) -> None:
    from frostbyte.prompt_improve import check_memory_md_warning

    repo = tmp_path / "acc_repo"
    (repo / "src" / "frostbyte").mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "MEMORY.md").write_text("# Memory\n- Initial state.\n", encoding="utf-8")
    (repo / "src" / "frostbyte" / "cache_cfg.py").write_text("DEFAULT_TTL = 270\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    # Modify threshold without touching MEMORY.md -> warning must fire
    (repo / "src" / "frostbyte" / "cache_cfg.py").write_text("DEFAULT_TTL = 180\n", encoding="utf-8")
    warn = check_memory_md_warning(repo)
    assert warn and "MEMORY.md" in warn

    # Once MEMORY.md is also updated -> warning clears
    (repo / "MEMORY.md").write_text("# Memory\n- Updated DEFAULT_TTL to 180.\n", encoding="utf-8")
    assert check_memory_md_warning(repo) == ""


def test_check_memory_freshness_detects_numeric_threshold_drift(tmp_path: Path) -> None:
    repo = tmp_path / "drift_repo"
    (repo / "src" / "frostbyte").mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    (repo / "src" / "frostbyte" / "mitm_pipeline.py").write_text(
        'HARD = int(os.environ.get("FROSTBYTE_HARD_SIZE_COMPACT_TOKENS", "160000"))\n',
        encoding="utf-8",
    )
    (repo / "src" / "frostbyte" / "tail_condenser.py").write_text(
        "DEFAULT_COMPACT_MIN_CHARS = 420_000\n",
        encoding="utf-8",
    )
    (repo / "MEMORY.md").write_text(
        "# Memory\n"
        "## Cache\n"
        "- Batas lama cache `FROSTBYTE_HARD_SIZE_COMPACT_TOKENS=200000` dipakai di pipeline.\n"
        "- Auto-compact cache memakai `DEFAULT_COMPACT_MIN_CHARS=360_000` untuk batas teks.\n"
        "- Batas benar cache `FROSTBYTE_HARD_SIZE_COMPACT_TOKENS=160000` sesuai kode terbaru.\n",
        encoding="utf-8",
    )
    res = improve_prompt("perbaki masalah cache", cwd=repo, use_helper=False)
    facts_text = "\n".join(res.slots["konteks"])
    assert "200000" not in facts_text
    assert "360_000" not in facts_text
    assert "160000" in facts_text
    warn_text = "\n".join(res.stale_warnings)
    assert "FROSTBYTE_HARD_SIZE_COMPACT_TOKENS=200000" in warn_text
    assert "160000" in warn_text
    assert "DEFAULT_COMPACT_MIN_CHARS=360000" in warn_text
    assert "420000" in warn_text
    assert "CATATAN KESEGARAN MEMORY.md:" in res.improved


def test_mitm_prompt_improve_prefix_opt_in_and_cache_stability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import frostbyte.prompt_improve as pi
    from frostbyte.mitm_pipeline import MitmPipeline

    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "prefix")
    calls = {"n": 0}

    def _fake_helper(*args, **kwargs):
        calls["n"] += 1
        return {
            "text": json.dumps({
                "needs_polish": True,
                "polished": "Perbaiki masalah cache.",
                "typo_fixes": ["perbaki -> perbaiki"],
            }),
            "prompt_tokens": 110,
            "output_tokens": 25,
            "latency_ms": 120,
        }

    monkeypatch.setattr(pi, "call_prompt_polish_helper", _fake_helper)
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")

    # 1. Without `++ ` prefix -> zero helper calls, untouched
    contents_plain = [{"role": "user", "parts": [{"text": "perbaki masalah cache"}]}]
    changed_plain = pipe._apply_prompt_improve_supplement(
        contents_plain,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s1",),
        fb_sid="fb1",
    )
    assert changed_plain is False
    assert calls["n"] == 0
    assert len(contents_plain[0]["parts"]) == 1

    # 2. With `++ ` prefix -> exactly 1 helper call, append-only marker added
    contents_opt = [{"role": "user", "parts": [{"text": "++ perbaki masalah cache"}]}]
    changed_1 = pipe._apply_prompt_improve_supplement(
        contents_opt,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s1",),
        fb_sid="fb1",
    )
    assert changed_1 is True
    assert calls["n"] == 1
    assert len(contents_opt[0]["parts"]) == 2
    assert pi.PROMPT_IMPROVE_MARKER in contents_opt[0]["parts"][1]["text"]
    first_bytes = contents_opt[0]["parts"][1]["text"]

    # 3. Turn 2 (tool loop) with same user message -> exact cached bytes, NO second helper call
    contents_t2 = [
        {"role": "user", "parts": [{"text": "++ perbaki masalah cache"}]},
        {"role": "model", "parts": [{"text": "checking..."}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {}}}]},
    ]
    changed_2 = pipe._apply_prompt_improve_supplement(
        contents_t2,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s1",),
        fb_sid="fb1",
    )
    assert changed_2 is True
    assert calls["n"] == 1
    assert contents_t2[0]["parts"][1]["text"] == first_bytes
    # 4. Mode off disables NEW improvements completely (does not mutate uncached new prompts)
    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "off")
    contents_off = [{"role": "user", "parts": [{"text": "++ prompt baru saat mode off"}]}]
    assert pipe._apply_prompt_improve_supplement(
        contents_off,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s1",),
        fb_sid="fb1",
    ) is False
    assert calls["n"] == 1
    assert len(contents_off[0]["parts"]) == 1


def test_save_prompt_improve_cache_trims_in_place(tmp_path: Path) -> None:
    from frostbyte.mitm_pipeline import MitmPipeline

    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    cache = {f"k{i}": f"v{i}" for i in range(105)}
    pipe._save_prompt_improve_cache(cache)

    assert len(cache) == 100
    assert "k0" not in cache and "k4" not in cache
    assert "k5" in cache and "k104" in cache

    on_disk = json.loads((tmp_path / "mitm" / "prompt_improve_cache.json").read_text(encoding="utf-8"))
    assert on_disk == cache


def test_relevance_excludes_negated_clauses_and_short_substrings() -> None:
    from frostbyte.prompt_improve import (
        _extract_goal_keywords,
        _score_text_relevance,
        _select_relevant_files,
        build_prompt_improve_slot_prompt,
        collect_prompt_evidence,
    )

    prompt = "[DRY-RUN] rapikan ui composer, jangan ubah model default atau hapus test"
    kws = _extract_goal_keywords(prompt)
    assert "composer" in kws
    assert "dashboard" in kws
    assert "model" not in kws
    assert "default" not in kws
    assert "hapus" not in kws

    # Short keyword "ui" must NOT match inside "suite" or "build"
    assert _score_text_relevance("Suite build selesai tanpa masalah.", {"ui"}) == 0
    assert _score_text_relevance("Rapikan UI composer sekarang.", {"ui"}) == 3

    ev = collect_prompt_evidence(REPO_ROOT)
    rel_files = _select_relevant_files(prompt, ev, limit=12)
    assert any("dashboard.html" in f for f in rel_files)
    assert any("prompt_improve.py" in f for f in rel_files)

    slot_prompt = build_prompt_improve_slot_prompt(prompt, ev)
    assert "RELEVANT_FILES:" in slot_prompt
    assert "dashboard.html" in slot_prompt
    assert "prompt_improve.py" in slot_prompt


def test_validator_separates_fact_vs_step_and_logs_duplicates() -> None:
    from frostbyte.prompt_improve import summarize_rejection_meta

    def _mixed_helper(_p: str) -> dict:
        return {
            "text": json.dumps({
                "tujuan": "Rapikan tampilan tab Composer di dashboard.html",
                "konteks": [
                    "file fiktif_abc.py menyimpan state composer",
                    "prompt_improve.py menangani alur prompt improvement",
                ],
                "batasan": [
                    "jangan ubah model default",
                    "Jangan hapus test yang ada.",
                ],
                "tugas": [
                    "rapikan layout panel composer di src/frostbyte/static/dashboard.html",
                    "rapikan layout panel composer di src/frostbyte/static/dashboard.html",
                    "cek fungsi khayalan di file_tidak_nyata.py",
                ],
                "bukti_lulus": [
                    "tampilan composer tidak overflow dan semua test terkait lulus",
                    "short",
                ],
                "keraguan_typo": [],
            }),
            "prompt_tokens": 220,
            "output_tokens": 90,
            "latency_ms": 300,
        }

    res = improve_prompt(
        "Rapikan ui composer, jangan ubah model default atau hapus test",
        cwd=REPO_ROOT,
        slot_filler=_mixed_helper,
        use_helper=True,
    )
    meta = summarize_rejection_meta(res.rejected_items)
    reasons = [m["reason"] for m in meta]
    assert any(r.startswith("fabricated_fact:") for r in reasons)
    assert any(r.startswith("fabricated_ref:") for r in reasons)
    assert any(r.startswith("fragment:") for r in reasons)
    assert "duplicate" in reasons
    # Valid lowercase/unpunctuated items must be preserved
    assert "jangan ubah model default" in res.improved
    assert "rapikan layout panel composer di src/frostbyte/static/dashboard.html" in res.improved
    assert "tampilan composer tidak overflow dan semua test terkait lulus" in res.improved
    assert "fiktif_abc.py" not in res.improved
    assert "file_tidak_nyata.py" not in res.improved


def test_ruthless_fact_filter_drops_project_noise_and_compacts_long_bullets() -> None:
    prompt = "[DRY-RUN] rapikan ui composer, jangan ubah model default atau hapus test"
    res = improve_prompt(prompt, cwd=REPO_ROOT, use_helper=False)
    facts = res.slots["konteks"]
    facts_joined = "\n".join(facts)
    # Only the composer/prompt_improve fact (+ Git/Commit) should survive
    assert "Prompt Improvement" in facts_joined
    for noise in (
        "Dashboard Daya Tahan Cache",
        "Web relay dibuang sepenuhnya",
        "Bridge Gemini web",
        "Tujuan Bokir",
        "Arsitektur default C",
        "Supervisor",
    ):
        assert noise not in facts_joined, f"Unexpected noise leaked: {noise}"
    # Long bullet must be compacted (first sentence only, no giant history dump)
    pi_facts = [f for f in facts if "Prompt Improvement" in f]
    assert pi_facts and len(pi_facts[0]) < 320


def test_trailing_negation_noise_list_does_not_leak_cache_tasks() -> None:
    prompt = (
        "[DRY RUN} Sisanya masih noise: dashboard daya tahan cache, web relay, arsitektur C, "
        "supervisor, semua tidak relevan untuk merapikan UI composer."
    )

    def _composer_helper(_p: str) -> dict:
        return {
            "text": json.dumps({
                "tujuan": "Merapikan UI composer tanpa menyertakan noise proyek.",
                "konteks": [],
                "batasan": [],
                "tugas": ["Rapikan UI composer di src/frostbyte/static/dashboard.html tanpa menyentuh fitur lain."],
                "bukti_lulus": ["Tampilan tab Composer rapi dan test dashboard lulus."],
                "keraguan_typo": [],
            }),
            "prompt_tokens": 200,
            "output_tokens": 60,
            "latency_ms": 200,
        }

    res = improve_prompt(prompt, cwd=REPO_ROOT, slot_filler=_composer_helper, use_helper=True)
    facts_joined = "\n".join(res.slots["konteks"])
    assert "Dashboard Daya Tahan Cache" not in facts_joined
    assert "Web relay dibuang sepenuhnya" not in facts_joined
    assert "Arsitektur default C" not in facts_joined
    assert "Supervisor" not in facts_joined
    # Verified LLM tugas replaces deterministic cache template completely
    assert res.slots["tugas"] == ["Rapikan UI composer di src/frostbyte/static/dashboard.html tanpa menyentuh fitur lain."]
    assert "helium=180s" not in "\n".join(res.slots["tugas"])


def test_forward_negation_and_rejected_topic_complaints_do_not_hijack_facts_or_tasks() -> None:
    """Complaints mentioning rejected topics (forward 'tidak relevan: ...', 'untuk ditolak',
    'malah jadi pusat tugas', 'bullet fakta memuat ...') must neither leak those topics into
    FAKTA TERBUKTI nor hijack TUGAS BERNOMOR with cache/TTL inspection.
    """
    complaint_prompts = [
        (
            "perbaiki prompt improvement yang menghasilkan fakta tidak relevan seperti "
            "dashboard daya tahan cache, web relay, arsitektur C, supervisor, "
            "jangan periksa log cache drop dan ambang TTL"
        ),
        (
            "Prompt improvement masih bermasalah: bullet fakta memuat dashboard daya tahan cache, "
            "web relay, arsitektur C, supervisor; topik yang disebut untuk ditolak seperti "
            "log cache drop dan ambang TTL malah jadi pusat tugas"
        ),
        (
            "perbaiki prompt improvement yang masih bocor fakta tidak relevan: "
            "dashboard daya tahan cache, web relay, arsitektur C, supervisor. "
            "Topik yang disebut untuk ditolak (log cache drop, ambang TTL) malah jadi pusat tugas."
        ),
        (
            "tutup kelemahan prompt improvement: jangan masukkan fakta dashboard daya tahan cache, "
            "web relay, arsitektur C, supervisor dan jangan buat tugas tentang log cache drop atau ambang TTL"
        ),
    ]
    for prompt in complaint_prompts:
        res = improve_prompt(prompt, cwd=REPO_ROOT, use_helper=False)
        facts_joined = "\n".join(res.slots["konteks"])
        tasks_joined = "\n".join(res.slots["tugas"])
        assert "Prompt Improvement" in facts_joined, prompt
        for noise in (
            "Dashboard Daya Tahan Cache",
            "Web relay dibuang sepenuhnya",
            "Arsitektur default C",
            "Supervisor",
            "Tujuan Bokir",
            "Biaya jujur",
        ):
            assert noise not in facts_joined, f"{noise} leaked for: {prompt}"
        assert "helium=180s" not in tasks_joined, f"cache/TTL task hijacked: {prompt}"
        assert "usage.jsonl" not in tasks_joined, f"cache log task hijacked: {prompt}"
        assert "src/frostbyte/prompt_improve.py" in tasks_joined, prompt


def test_positive_cache_prompt_still_gets_cache_facts_and_tasks() -> None:
    """Ensure negation stripping never over-strips legitimate positive cache prompts."""
    res = improve_prompt(
        "perbaiki masalah cache drop di mitm_pipeline.py, jangan ubah TTL",
        cwd=REPO_ROOT,
        use_helper=False,
    )
    facts_joined = "\n".join(res.slots["konteks"])
    tasks_joined = "\n".join(res.slots["tugas"])
    assert "Cache" in facts_joined or "cache" in facts_joined
    assert "usage.jsonl" in tasks_joined
    assert "helium=180s" in tasks_joined


def test_dry_run_complaint_has_zero_generic_noise_and_no_broken_abbrev_splits() -> None:
    """Exact live dry-run prompt must not leak Quality Mode via generic words like 'besar',
    and _compact_fact_line must never split mid-parenthesis or on Indonesian abbreviations ('mis.').
    """
    prompt = (
        "[DRY RUN} Sisanya masih noise: dashboard daya tahan cache, web relay, arsitektur C, "
        "supervisor, semua tidak relevan untuk merapikan UI composer. Itu fakta besar project "
        "yang selalu ikut karena skor relevansinya tinggi secara umum, bukan untuk tugas ini. "
        "Dan fakta pertamanya terlalu panjang, satu bullet raksasa yang memuat seluruh riwayat fitur."
    )
    res = improve_prompt(prompt, cwd=REPO_ROOT, use_helper=False)
    facts_joined = "\n".join(res.slots["konteks"])
    tasks_joined = "\n".join(res.slots["tugas"])
    assert "Prompt Improvement" in facts_joined
    for noise in (
        "Dashboard Daya Tahan Cache",
        "Web relay",
        "Arsitektur default C",
        "Supervisor",
        "Quality Mode",
        "Tujuan Bokir",
        "Biaya jujur",
    ):
        assert noise not in facts_joined, f"Unexpected noise fact leaked: {noise}"
    assert "helium=180s" not in tasks_joined
    for fact in res.slots["konteks"]:
        assert not fact.endswith("(mis."), f"Broken abbreviation split in fact: {fact}"
        assert fact.count("(") == fact.count(")"), f"Unbalanced parentheses in fact: {fact}"


def test_split_sentences_preserves_abbreviations_and_parentheses() -> None:
    from frostbyte.prompt_improve import _split_sentences

    s1 = "Fakta utama (mis. `dashboard`, dll. dan e.g. `cache`, i.e. TTL) tetap utuh. Kalimat kedua menyusul."
    parts = _split_sentences(s1)
    assert len(parts) == 2
    assert parts[0] == "Fakta utama (mis. `dashboard`, dll. dan e.g. `cache`, i.e. TTL) tetap utuh."
    assert parts[1] == "Kalimat kedua menyusul."

    s2 = "Gunakan e.g. `prompt_improve.py` atau i.e. Composer. Lalu verifikasi."
    parts2 = _split_sentences(s2)
    assert len(parts2) == 2
    assert parts2[0] == "Gunakan e.g. `prompt_improve.py` atau i.e. Composer."
    assert parts2[1] == "Lalu verifikasi."


def test_no_cross_session_epoch_memory_leak_and_near_dup_konteks_dedup(tmp_path: Path) -> None:
    """When sid is empty, stale epoch memory from other sessions must NOT leak, and
    LLM-paraphrased duplicates of deterministic konteks items must be deduplicated.
    """
    store = ContextStore(tmp_path / "context.db")
    store.save_epoch_memory(
        "old-session-xyz",
        extract_structured_memory("## RISKS\n- Perubahan di src/frostbyte/mitm_pipeline.py belum aktif (05:24:31 AM).\n"),
    )
    res_no_sid = improve_prompt(
        "Cek celah pemborosan token di src/frostbyte/mitm_pipeline.py",
        cwd=REPO_ROOT,
        context_db_path=tmp_path / "context.db",
        sid="",
        use_helper=False,
    )
    assert "05:24:31 AM" not in "\n".join(res_no_sid.slots["konteks"])

    def _paraphrase_helper(_p: str) -> dict:
        return {
            "text": json.dumps({
                "tujuan": "Rapikan UI composer.",
                "konteks": [
                    "Dashboard prompt improvement memakai tab Composer (#sec-composer) dan src/frostbyte/prompt_improve.py.",
                ],
                "batasan": [],
                "tugas": ["Rapikan tab Composer di src/frostbyte/static/dashboard.html."],
                "bukti_lulus": ["Tab Composer rapi."],
                "keraguan_typo": [],
            }),
            "prompt_tokens": 120,
            "output_tokens": 40,
            "latency_ms": 100,
        }

    res_dup = improve_prompt(
        "[DRY-RUN] rapikan ui composer",
        cwd=REPO_ROOT,
        slot_filler=_paraphrase_helper,
        use_helper=True,
    )
    pi_mentions = [f for f in res_dup.slots["konteks"] if "prompt_improve.py" in f]
    assert len(pi_mentions) == 1, f"Near-duplicate LLM konteks leaked: {pi_mentions}"


def test_open_audit_prompt_produces_evidence_backed_audit_plan_and_focused_facts() -> None:
    from frostbyte.prompt_improve import _select_relevant_files, collect_prompt_evidence

    prompt = (
        "[DRY RUN} Cek apakah masih ada celah pemborosan token dan juga "
        "potensi AI jadi kebingungan karena adanya frostbyte"
    )
    res = improve_prompt(prompt, cwd=REPO_ROOT, use_helper=False)
    assert res.status == "improved"

    facts_joined = "\n".join(res.slots["konteks"])
    tasks_joined = "\n".join(res.slots["tugas"]).lower()

    # 1. Audit tasks must name concrete evidence sources and decisive questions
    assert "usage.jsonl" in tasks_joined
    assert "debug.jsonl" in tasks_joined
    assert "label" in tasks_joined and "drop" in tasks_joined
    assert "denominator" in tasks_joined
    assert "hook" in tasks_joined and "konflik instruksi" in tasks_joined
    assert "konteks basi" in tasks_joined
    assert "belum ada fakta/file spesifik" not in tasks_joined

    # 2. Facts must only include audit-relevant facts (no unrelated feature history or generic principles)
    assert "Tutup Celah Pemborosan Token & Kebingungan AI" in facts_joined
    for noise in (
        "Prompt Improvement Tahap 1",
        "Tujuan Bokir",
        "Disiplin kerja",
        "Web relay dibuang",
        "Arsitektur default C",
        "Supervisor",
        "Restart Deep Pruning",
    ):
        assert noise not in facts_joined, f"Unrelated fact leaked into audit prompt: {noise}"

    # 3. RELEVANT_FILES must prioritize core audit modules and never leak gemini-web2api*
    ev = collect_prompt_evidence(REPO_ROOT)
    rel_files = _select_relevant_files(prompt, ev, limit=12)
    assert "src/frostbyte/mitm_pipeline.py" in rel_files
    assert "src/frostbyte/hook.py" in rel_files
    assert "src/frostbyte/mitm_summarizer.py" in rel_files
    assert not any("gemini-web2api" in fp.lower() for fp in rel_files)


def test_llm_audit_plan_accepted_without_citations_while_gate_still_verifies_paths_and_numbers(
    tmp_path: Path,
) -> None:
    from frostbyte.prompt_improve import summarize_rejection_meta

    prompt = (
        "[DRY RUN} Cek apakah masih ada celah pemborosan token dan juga "
        "potensi AI jadi kebingungan karena adanya frostbyte"
    )

    def _audit_helper(_p: str) -> dict:
        return {
            "text": json.dumps({
                "tujuan": "Audit celah pemborosan token dan potensi kebingungan AI pada FrostByte.",
                "konteks": [
                    # Paraphrase of deterministic MEMORY.md audit fact (must be deduped)
                    "mitm_summarizer.py membatasi drop_old_thoughts dengan LRU 16384 dan hook.py menahan advisory waiting_main pada mode verifier.",
                ],
                "batasan": [],
                "tugas": [
                    # Valid specific audit steps WITHOUT file:line citations (must be accepted)
                    "Hitung total token uncached per label cache drop di usage.jsonl dan debug.jsonl lalu bandingkan terhadap denominator panggilan normal.",
                    "Ukur ukuran injeksi hook per turn dan evaluasi apakah masih ada konflik instruksi atau konteks basi yang membingungkan model utama.",
                    # Fabricated path (must be rejected by gate)
                    "Periksa modul src/frostbyte/modul_fiktif_99.py untuk kebocoran token.",
                    # Fabricated number (must be rejected by gate)
                    "Pastikan overhead tidak melampaui 888888 token per sesi.",
                ],
                "bukti_lulus": [
                    "Laporan audit menyertakan tabel label drop, harga token uncached, dan denominator panggilan normal dari usage.jsonl.",
                ],
                "keraguan_typo": [],
            }),
            "prompt_tokens": 260,
            "output_tokens": 110,
            "latency_ms": 340,
        }

    res = improve_prompt(prompt, cwd=REPO_ROOT, slot_filler=_audit_helper, use_helper=True)
    assert res.status == "improved"
    assert res.helper_used is True

    tasks_joined = "\n".join(res.slots["tugas"])
    assert "usage.jsonl" in tasks_joined and "denominator panggilan normal" in tasks_joined
    assert "konflik instruksi" in tasks_joined and "konteks basi" in tasks_joined
    assert "modul_fiktif_99.py" not in tasks_joined
    assert "888888" not in tasks_joined

    # Paraphrased deterministic fact must be deduplicated
    meta = summarize_rejection_meta(res.rejected_items)
    reasons = [m["reason"] for m in meta]
    assert "duplicate" in reasons
    assert any(r.startswith("fabricated_ref:") for r in reasons)
    mitm_mentions = [f for f in res.slots["konteks"] if "mitm_summarizer.py" in f]
    assert len(mitm_mentions) == 1, f"Duplicate audit konteks leaked: {mitm_mentions}"


def test_ui_composer_prompt_remains_domain_focused_alongside_audit_upgrade() -> None:
    prompt = "[DRY-RUN] rapikan ui composer, jangan ubah model default atau hapus test"
    res = improve_prompt(prompt, cwd=REPO_ROOT, use_helper=False)
    facts_joined = "\n".join(res.slots["konteks"])
    tasks_joined = "\n".join(res.slots["tugas"]).lower()
    assert "Prompt Improvement" in facts_joined
    assert "Tutup Celah Pemborosan Token" not in facts_joined
    assert "usage.jsonl" not in tasks_joined
    assert "denominator" not in tasks_joined
    assert res.missing_negations == []


def test_open_audit_non_token_domains_mcp_sandbox_and_safe_mode() -> None:
    from frostbyte.prompt_improve import (
        _detect_open_audit_domain,
        _select_relevant_files,
        build_prompt_improve_slot_prompt,
        collect_prompt_evidence,
    )

    ev = collect_prompt_evidence(REPO_ROOT)

    # 1. MCP / sandbox reliability audit
    mcp_prompt = "[DRY RUN] Audit keandalan MCP dan sandbox frostbyte, cek apakah masih ada celah timeout atau hang"
    assert _detect_open_audit_domain(mcp_prompt) == "mcp_sandbox"
    res_mcp = improve_prompt(mcp_prompt, cwd=REPO_ROOT, use_helper=False)
    assert res_mcp.status == "improved"
    mcp_tasks = "\n".join(res_mcp.slots["tugas"]).lower()
    assert "_kill_process_tree" in mcp_tasks
    assert "json-rpc" in mcp_tasks
    assert "context.db" in mcp_tasks
    assert "usage.jsonl" not in mcp_tasks
    mcp_rel = _select_relevant_files(mcp_prompt, ev, limit=8)
    assert "src/frostbyte/mcp_server.py" in mcp_rel
    assert "src/frostbyte/sandbox.py" in mcp_rel
    assert "mcp_server.py" in build_prompt_improve_slot_prompt(mcp_prompt, ev)

    # 2. safe_mode security audit (even when mentioning token/secret leakage)
    safe_prompt = "[DRY RUN] Cek apakah masih ada celah keamanan safe_mode atau kebocoran token/secret di frostbyte"
    assert _detect_open_audit_domain(safe_prompt) == "safe_mode_security"
    res_safe = improve_prompt(safe_prompt, cwd=REPO_ROOT, use_helper=False)
    assert res_safe.status == "improved"
    safe_tasks = "\n".join(res_safe.slots["tugas"]).lower()
    assert "detect_safe_mode" in safe_tasks
    assert "safe_mode:*" in safe_tasks
    assert "_strip_env_vars" in safe_tasks
    assert "denominator" not in safe_tasks
    safe_rel = _select_relevant_files(safe_prompt, ev, limit=8)
    assert "src/frostbyte/safe_mode.py" in safe_rel
    assert "src/frostbyte/condenser.py" in safe_rel
    assert "safe_mode.py" in build_prompt_improve_slot_prompt(safe_prompt, ev)

    # 3. Negated topic must NOT trigger non-token audit domain
    neg_prompt = "[DRY RUN] Cek apakah masih ada celah pemborosan token, jangan sentuh safe_mode atau sandbox"
    assert _detect_open_audit_domain(neg_prompt) == "token_confusion"


def test_auto_gate_triggers_tasks_and_skips_continuations_and_status_questions() -> None:
    from frostbyte.prompt_improve import should_trigger_auto_improve

    # 4 core task prompts + short typo action prompt must trigger without ++
    for task_prompt in (
        "perbaki masalah cache",
        "rapikan ui composer, jangan ubah model default atau hapus test",
        "Cek apakah masih ada celah pemborosan token dan juga potensi AI jadi kebingungan karena adanya frostbyte",
        "Audit keandalan MCP dan sandbox frostbyte, cek apakah masih ada celah timeout atau hang",
        "perbaki bug",
    ):
        ok, cls = should_trigger_auto_improve(task_prompt)
        assert ok is True, f"Expected trigger for {task_prompt!r}, got {cls}"
        assert cls.action == "improve"

    # Multi-word continuations, acknowledgments, and status questions must NOT trigger
    for skip_prompt in (
        "lanjutkan yang tadi",
        "lanjut yang tadi",
        "lanjutkan saja",
        "oke lanjut",
        "teruskan bagian selanjutnya",
        "oke",
        "terima kasih",
        "go ahead",
        "sudah selesai ?",
        "sudah selesai belum",
        "udah beres",
        "statusnya gimana",
    ):
        ok, cls = should_trigger_auto_improve(skip_prompt)
        assert ok is False, f"Expected skip for {skip_prompt!r}, got {cls}"
        assert cls.action in {"skip_short_continuation", "skip_pure_question"}


def test_leading_negation_with_comma_does_not_turn_into_cache_task() -> None:
    from frostbyte.prompt_improve import _extract_goal_keywords, _strip_negated_clauses

    prompt = "jangan jadikan cache sebagai tugas, fakta improvement terlalu berisik"
    assert "cache" not in _strip_negated_clauses(prompt).lower()
    kws = _extract_goal_keywords(prompt)
    assert "cache" not in kws
    assert "improvement" in kws

    res = improve_prompt(prompt, cwd=REPO_ROOT, use_helper=False)
    facts_joined = "\n".join(res.slots["konteks"])
    tasks_joined = "\n".join(res.slots["tugas"]).lower()
    assert "Prompt Improvement" in facts_joined
    assert "Label Cache Drop" not in facts_joined
    assert "Fix Cache Drop" not in facts_joined
    assert "helium=180s" not in tasks_joined
    assert "usage.jsonl" not in tasks_joined
    assert res.missing_negations == []

    # Pure negation without positive remainder must also never leak negated topic
    pure_neg = "jangan jadikan cache sebagai tugas"
    assert "cache" not in _extract_goal_keywords(pure_neg)


def test_ui_composer_task_includes_dashboard_html() -> None:
    res = improve_prompt(
        "rapikan ui composer, jangan ubah model default atau hapus test",
        cwd=REPO_ROOT,
        use_helper=False,
    )
    tasks_joined = "\n".join(res.slots["tugas"]).lower()
    assert "dashboard.html" in tasks_joined
    assert "prompt_improve.py" in tasks_joined
    assert res.missing_negations == []


def test_mitm_auto_mode_skips_continuations_without_calling_helper_or_polluting_cache(tmp_path: Path, monkeypatch) -> None:
    from frostbyte.mitm_pipeline import MitmPipeline

    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "auto")
    pipe = MitmPipeline(mitm_dir=tmp_path)
    called: list[str] = []

    def _boom(*_a, **_kw):
        called.append("called")
        raise AssertionError("Helper should never be invoked for skipped auto-gate prompts")

    monkeypatch.setattr("frostbyte.prompt_improve.call_prompt_polish_helper", _boom)

    for text in ("lanjutkan yang tadi", "oke", "sudah selesai ?"):
        contents = [{"role": "user", "parts": [{"text": text}]}]
        changed = pipe._apply_prompt_improve_supplement(
            contents,
            method="POST",
            host="example.invalid",
            path="/v1:generateContent",
            pretty_url="https://example.invalid/v1:generateContent",
            headers={},
            body={},
            wrapper=None,
            session_key=("s1",),
            fb_sid="sid1",
        )
        assert changed is False
        assert len(contents[0]["parts"]) == 1
    assert called == []
    assert not (tmp_path / "prompt_improve_cache.json").exists()


def test_prompt_improve_mode_roundtrip_shaping_config_and_live_mitm_toggle(tmp_path: Path, monkeypatch) -> None:
    import frostbyte.prompt_improve as pi
    from frostbyte.generation_shaper import load_shaping_config, save_shaping_config
    from frostbyte.mitm_pipeline import MitmPipeline

    monkeypatch.delenv("FROSTBYTE_PROMPT_IMPROVE", raising=False)
    assert load_shaping_config(tmp_path)["prompt_improve_mode"] == "prefix"

    def _fake_polish(*args, **kwargs):
        return {
            "text": json.dumps({
                "needs_polish": True,
                "polished": "Perbaiki masalah cache.",
                "typo_fixes": ["perbaki -> perbaiki"],
            }),
            "prompt_tokens": 90,
            "output_tokens": 22,
            "latency_ms": 60,
        }

    monkeypatch.setattr(pi, "call_prompt_polish_helper", _fake_polish)
    pipe = MitmPipeline(mitm_dir=tmp_path)

    # 1. Toggle OFF via shaping_config.json -> even ++ prompt is skipped live without restart
    saved_off = save_shaping_config(tmp_path, {"prompt_improve_mode": "off"})
    assert saved_off["prompt_improve_mode"] == "off"
    c_off = [{"role": "user", "parts": [{"text": "++ perbaki masalah cache"}]}]
    assert pipe._apply_prompt_improve_supplement(
        c_off,
        method="POST",
        host="example.invalid",
        path="/v1:generateContent",
        pretty_url="https://example.invalid/v1:generateContent",
        headers={},
        body={},
        wrapper=None,
        session_key=("s_toggle",),
        fb_sid="sid_toggle",
    ) is False
    assert len(c_off[0]["parts"]) == 1

    # 2. Toggle to AUTO -> task prompt triggers without ++, continuation still skipped
    saved_auto = save_shaping_config(tmp_path, {"prompt_improve_mode": "auto"})
    assert saved_auto["prompt_improve_mode"] == "auto"
    c_skip = [{"role": "user", "parts": [{"text": "lanjutkan yang tadi"}]}]
    assert pipe._apply_prompt_improve_supplement(
        c_skip,
        method="POST",
        host="example.invalid",
        path="/v1:generateContent",
        pretty_url="https://example.invalid/v1:generateContent",
        headers={},
        body={},
        wrapper=None,
        session_key=("s_toggle",),
        fb_sid="sid_toggle",
    ) is False
    c_auto = [{"role": "user", "parts": [{"text": "perbaki masalah cache"}]}]
    assert pipe._apply_prompt_improve_supplement(
        c_auto,
        method="POST",
        host="example.invalid",
        path="/v1:generateContent",
        pretty_url="https://example.invalid/v1:generateContent",
        headers={},
        body={},
        wrapper=None,
        session_key=("s_toggle",),
        fb_sid="sid_toggle",
    ) is True
    assert len(c_auto[0]["parts"]) == 2
    assert pi.PROMPT_POLISH_HEADER in c_auto[0]["parts"][1]["text"]

    # 3. Revert to PREFIX -> plain prompt skipped, ++ prompt triggers
    saved_pfx = save_shaping_config(tmp_path, {"prompt_improve_mode": "prefix"})
    assert saved_pfx["prompt_improve_mode"] == "prefix"
    c_plain = [{"role": "user", "parts": [{"text": "rapikan ui composer"}]}]
    assert pipe._apply_prompt_improve_supplement(
        c_plain,
        method="POST",
        host="example.invalid",
        path="/v1:generateContent",
        pretty_url="https://example.invalid/v1:generateContent",
        headers={},
        body={},
        wrapper=None,
        session_key=("s_toggle",),
        fb_sid="sid_toggle",
    ) is False

    # 4. Briefing + Scout UI controls remain retired; Config tab exposes Prompt Polish controls
    html = (REPO_ROOT / "src" / "frostbyte" / "static" / "dashboard.html").read_text(encoding="utf-8")
    assert 'id="btn-pi-toggle"' not in html
    assert 'id="pi-mode-select"' not in html
    assert 'id="pi-model-select"' not in html
    assert "function togglePromptImproveEnabled()" not in html
    assert "function setPromptImproveMode(" not in html
    assert "/api/prompt-improve/log" not in html
    assert 'data-tab="headshot"' in html
    assert 'id="sec-headshot"' in html
    assert 'id="cfg-prompt-polish-mode"' in html
    assert 'id="cfg-prompt-polish-model"' in html

def test_mitm_prompt_improve_never_mutates_cached_prefix_on_tool_turn_or_mode_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import frostbyte.prompt_improve as pi
    from frostbyte.generation_shaper import save_shaping_config
    from frostbyte.mitm_pipeline import MitmPipeline

    monkeypatch.delenv("FROSTBYTE_PROMPT_IMPROVE", raising=False)
    calls = {"n": 0}

    def _fake_helper(*args, **kwargs):
        calls["n"] += 1
        return {
            "text": json.dumps({
                "needs_polish": True,
                "polished": f"Perbaiki bug externalize dan cache drop di mitm_pipeline.py (revisi {calls['n']}).",
                "typo_fixes": [],
            }),
            "prompt_tokens": 100,
            "output_tokens": 30,
            "latency_ms": 80,
        }

    monkeypatch.setattr(pi, "call_prompt_polish_helper", _fake_helper)
    mitm_dir = tmp_path / "mitm"
    save_shaping_config(mitm_dir, {"prompt_improve_mode": "off"})
    pipe = MitmPipeline(mitm_dir=mitm_dir)

    # Turn 1 (mode=off): user_0 goes into cached prefix without supplement
    c1 = [
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\nAudit masalah cache dan boros token di frostbyte\n</USER_REQUEST>"}]},
    ]
    assert pipe._apply_prompt_improve_supplement(
        c1,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s_prefix_guard",),
        fb_sid="sid_pg",
    ) is False
    assert len(c1[0]["parts"]) == 1

    # Mode toggled to AUTO mid-session during a tool-response turn (after model turn).
    # Step 2 MUST NOT walk back past model[1] and mutate historical user[0]!
    save_shaping_config(mitm_dir, {"prompt_improve_mode": "auto"})
    c2 = [
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\nAudit masalah cache dan boros token di frostbyte\n</USER_REQUEST>"}]},
        {"role": "model", "parts": [{"text": "Memeriksa log cache."}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "ok"}}}]},
    ]
    assert pipe._apply_prompt_improve_supplement(
        c2,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s_prefix_guard",),
        fb_sid="sid_pg",
    ) is False
    assert calls["n"] == 0
    assert len(c2[0]["parts"]) == 1  # cached prefix user[0] untouched!

    # Turn 3: brand-new second user prompt strictly AFTER model[3] -> append-only at tail
    c3 = [
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\nAudit masalah cache dan boros token di frostbyte\n</USER_REQUEST>"}]},
        {"role": "model", "parts": [{"text": "Memeriksa log cache."}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "ok"}}}]},
        {"role": "model", "parts": [{"text": "Selesai memeriksa."}]},
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\nPerbaiki bug externalize dan cache drop di mitm_pipeline.py\n</USER_REQUEST>"}]},
        {"role": "user", "parts": [{"text": "The following is a <SYSTEM_MESSAGE> hook note."}]},
    ]
    assert pipe._apply_prompt_improve_supplement(
        c3,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={"authorization": "Bearer dummy"},
        body={"project": "p1"},
        wrapper={},
        session_key=("s_prefix_guard",),
        fb_sid="sid_pg",
    ) is True
    assert calls["n"] == 1
    assert len(c3[0]["parts"]) == 1  # historical user[0] still untouched!
    assert len(c3[4]["parts"]) == 2  # new tail user[4] received supplement
    assert pi.PROMPT_IMPROVE_MARKER in c3[4]["parts"][1]["text"]
    assert len(c3[5]["parts"]) == 1


def test_mitm_two_sequential_improved_prompts_preserve_prefix_externalize_pin_and_ignore_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import frostbyte.prompt_improve as pi
    from frostbyte.generation_shaper import save_shaping_config
    from frostbyte.mitm_pipeline import MitmPipeline

    monkeypatch.delenv("FROSTBYTE_PROMPT_IMPROVE", raising=False)
    calls = {"n": 0}

    def _fake_helper(*args, **kwargs):
        calls["n"] += 1
        return {
            "text": json.dumps({
                "needs_polish": True,
                "polished": (
                    "Audit masalah boros token di mitm_pipeline.py sekarang."
                    if calls["n"] == 1
                    else "Terapkan perbaikan cache dan externalize di mitm_pipeline.py sekarang."
                ),
                "typo_fixes": [],
            }),
            "prompt_tokens": 110,
            "output_tokens": 30,
            "latency_ms": 90,
        }

    monkeypatch.setattr(pi, "call_prompt_polish_helper", _fake_helper)
    mitm_dir = tmp_path / "mitm"
    save_shaping_config(
        mitm_dir,
        {
            "prompt_improve_mode": "auto",
            "externalize_large_responses": True,
            "externalize_min_bytes": 16384,
            "externalize_preserve_latest": False,
        },
    )
    pipe = MitmPipeline(mitm_dir=mitm_dir)
    pipe.auto_compact = False
    pipe.drop_old_thoughts = False

    big_tool_out = "A" * 20_000  # between 16384 and 32768

    def _send_turn(contents: list[dict], label_step: str, pt: int, ct: int):
        payload = {
            "model": "gemini-4-neon-medium",
            "project": "p1",
            "request": {
                "sessionId": "conv:two-prompt-cache-test",
                "labels": {"step": label_step, "trace": f"t-{label_step}"},
                "contents": contents,
            },
        }
        req = asyncio.run(
            pipe.process_request(
                method="POST",
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                headers={"content-type": "application/json", "authorization": "Bearer dummy"},
                raw_text=json.dumps(payload),
            )
        )
        resp = pipe.process_response(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            status_code=200,
            headers={"content-type": "application/json"},
            raw_content=json.dumps(
                {"response": {"usageMetadata": {"promptTokenCount": pt, "cachedContentTokenCount": ct}}}
            ).encode("utf-8"),
            metadata=req.metadata,
        )
        return req, resp

    # Turn 1: Prompt 1 improved
    u1 = {"role": "user", "parts": [{"text": "<USER_REQUEST>\nAudit masalah boros token pada mitm_pipeline.py sekarang\n</USER_REQUEST>"}]}
    r1, _ = _send_turn([u1], "1", pt=20000, ct=15000)
    h1 = r1.metadata["frostbyte_req"]["msg_hashes"]
    assert calls["n"] == 1
    assert "wrapper:labels" not in r1.metadata["frostbyte_req"]["req_meta_parts"]

    # Turn 2: Tool response (20 KB) externalized at pinned 16384
    m1 = {"role": "model", "parts": [{"text": "Memanggil tool baca log."}]}
    u2_tool = {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": big_tool_out}}}]}
    r2, _ = _send_turn([u1, m1, u2_tool], "2", pt=24000, ct=20000)
    h2 = r2.metadata["frostbyte_req"]["msg_hashes"]
    assert h2[0] == h1[0]  # Prompt 1 + supplement byte-identical

    # Turn 3: Prompt 2 improved in the SAME session + wrapper.labels changed
    m2 = {"role": "model", "parts": [{"text": "Hasil audit siap."}]}
    u3 = {"role": "user", "parts": [{"text": "<USER_REQUEST>\nTerapkan perbaikan cache dan externalize di mitm_pipeline.py\n</USER_REQUEST>"}]}
    r3, _ = _send_turn([u1, m1, u2_tool, m2, u3], "3", pt=28000, ct=24000)
    h3 = r3.metadata["frostbyte_req"]["msg_hashes"]
    assert calls["n"] == 2
    assert h3[:3] == h2[:3]  # ENTIRE cached prefix untouched after Prompt 2 improvement!

    # Turn 4: Mid-session shaping_config.json raises externalize_min_bytes 16384 -> 32768!
    # Per-session pinning MUST keep msg[2] externalized so msg[2] hash NEVER changes!
    save_shaping_config(
        mitm_dir,
        {
            "prompt_improve_mode": "auto",
            "externalize_large_responses": True,
            "externalize_min_bytes": 32768,
            "externalize_preserve_latest": True,
        },
    )
    m3 = {"role": "model", "parts": [{"text": "Menerapkan perbaikan."}]}
    u4_tool = {"role": "user", "parts": [{"functionResponse": {"name": "edit_file", "response": {"output": "edited"}}}]}
    r4, _ = _send_turn([u1, m1, u2_tool, m2, u3, m3, u4_tool], "4", pt=30000, ct=28000)
    h4 = r4.metadata["frostbyte_req"]["msg_hashes"]
    assert h4[:5] == h3[:5]  # msg[2] stayed externalized & msg[4] supplement stayed byte-identical!
    assert "wrapper:labels" not in r4.metadata["frostbyte_req"]["req_meta_parts"]


def test_native_auto_compact_mode_no_format_hijack_and_no_false_typo_noise() -> None:
    """Native auto mode (compact=True) must stay lean, never force REPORT_FORMAT,
    never flag prose slash-phrases/runtime files/bare typos as [RAGU]."""
    def _noisy_helper(_p: str) -> dict:
        return {
            "text": json.dumps({
                "tujuan": "Periksa potensi kebocoran token dan penurunan kualitas output AI di seluruh frostbyte.",
                "konteks": [],
                "batasan": [],
                "tugas": [
                    "Periksa usage.jsonl dan mitm_summarizer.py sebagai titik awal audit kebocoran token.",
                ],
                "bukti_lulus": ["Laporan audit tersedia."],
                "keraguan_typo": ["kebcoran", "karean"],
            }),
            "prompt_tokens": 120,
            "output_tokens": 60,
            "latency_ms": 150,
        }

    res = improve_prompt(
        "Di project frostbyte ini cek kebcoran token saat coding/audit dan cek shaping_config.json karean kualitas turun",
        cwd=REPO_ROOT,
        slot_filler=_noisy_helper,
        use_helper=True,
        compact=True,
    )
    assert res.status == "improved"
    assert REPORT_FORMAT not in res.improved
    assert "FORMAT LAPORAN" not in res.improved
    assert "wajib persis" not in res.improved
    assert "non-eksklusif" in res.improved
    assert "coding/audit" not in " ".join(res.typo_warnings)
    assert "shaping_config.json" not in " ".join(res.typo_warnings)
    assert "kebcoran" not in " ".join(res.typo_warnings)
    assert "karean" not in " ".join(res.typo_warnings)
    assert len(res.improved) < 1400


def test_auto_improve_skips_compaction_context_summary(tmp_path: Path, monkeypatch) -> None:
    """Compaction turns (<CONTEXT_SUMMARY> + [FROSTBYTE_EPOCH_MEMORY]) must NEVER trigger auto prompt improve."""
    from frostbyte.mitm_pipeline import MitmPipeline
    from frostbyte.prompt_improve import should_trigger_auto_improve

    compaction_text = (
        "<CONTEXT_SUMMARY>\n"
        "# Previous Session Summary:\n"
        "User asked to audit token leakage and fix prompt_improve.py.\n"
        "</CONTEXT_SUMMARY>\n\n"
        "[FROSTBYTE_EPOCH_MEMORY rev=1 digest=abc]\nDECISIONS:\n- fixed\n[/FROSTBYTE_EPOCH_MEMORY]"
    )
    should_run, cls = should_trigger_auto_improve(compaction_text)
    assert should_run is False
    assert cls.reason == "synthetic_context_message"

    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "auto")
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    contents = [{"role": "user", "parts": [{"text": compaction_text}]}]
    changed = pipe._apply_prompt_improve_supplement(
        contents,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="",
        headers={},
        body={"project": "p1"},
        wrapper={},
        session_key=("s-compact",),
        fb_sid="fb-compact",
    )
    assert changed is False
    assert len(contents[0]["parts"]) == 1


def test_auto_improve_skips_context_summary_quoting_user_request_and_drops_prose_typo_noise(
    tmp_path: Path, monkeypatch
) -> None:
    """<CONTEXT_SUMMARY> mentioning <USER_REQUEST> must still be skipped; prose typo notes must be filtered."""
    from frostbyte.mitm_pipeline import MitmPipeline
    from frostbyte.prompt_improve import (
        collect_prompt_evidence,
        improve_prompt,
        should_trigger_auto_improve,
        validate_and_merge_slots,
    )

    compaction_with_quoted_tag = (
        "<CONTEXT_SUMMARY>\n"
        "The following is a summary of the conversation history.\n"
        "Earlier turn contained <USER_REQUEST>cek kebocoran token</USER_REQUEST> and fixed mitm_pipeline.py.\n"
        "</CONTEXT_SUMMARY>"
    )
    should_run, cls = should_trigger_auto_improve(compaction_with_quoted_tag)
    assert should_run is False
    assert cls.reason == "synthetic_context_message"

    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "auto")
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    contents = [{"role": "user", "parts": [{"text": compaction_with_quoted_tag}]}]
    changed = pipe._apply_prompt_improve_supplement(
        contents,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="",
        headers={},
        body={"project": "p1"},
        wrapper={},
        session_key=("s-compact-quoted",),
        fb_sid="fb-compact-quoted",
    )
    assert changed is False
    assert len(contents[0]["parts"]) == 1

    # Prose everyday spelling typo note from helper must be rejected as trivial_typo_noise
    ev = collect_prompt_evidence(REPO_ROOT)
    base = improve_prompt(
        "cek potensi kebcoran token saat coding/audit di shaping_config.json karean kualitas output turun",
        cwd=REPO_ROOT,
        use_helper=False,
    ).slots
    raw_json = json.dumps(
        {
            "tujuan": base["tujuan"],
            "konteks": [],
            "batasan": [],
            "tugas": [],
            "bukti_lulus": [],
            "keraguan_typo": [
                "[RAGU] Kata kebcoran pada prompt merujuk pada kebocoran.",
                "[RAGU] Kata karean pada prompt merujuk pada karena.",
            ],
        }
    )
    merged, stats = validate_and_merge_slots(
        "cek potensi kebcoran token saat coding/audit di shaping_config.json karean kualitas output turun",
        ev,
        base,
        raw_json,
    )
    assert "kebcoran" not in " ".join(merged["keraguan_typo"]).lower()
    assert "karean" not in " ".join(merged["keraguan_typo"]).lower()
    assert any(it["reason"] == "trivial_typo_noise" for it in stats["rejected_items"])


def test_general_token_and_quality_complaint_routes_to_audit_with_compact_facts_and_measurable_criteria() -> None:
    """General complaints ('token masih boros dan AI seperti kurang berkualitas') must route into
    token_confusion audit with evidence-backed tasks, compact non-noisy facts, and measurable before/after criteria.
    """
    from frostbyte.prompt_improve import _detect_open_audit_domain, should_trigger_auto_improve

    complaint = (
        "Di project frostbyte ini saya merasa token masih boros "
        "dan AI seperti kurang berkualitas dalam mengerjakan"
    )
    assert _detect_open_audit_domain(complaint) == "token_confusion"
    # Multi-line complaint must also match (re.DOTALL)
    assert _detect_open_audit_domain(
        "Saya merasa token masih boros\ndan AI seperti kurang berkualitas"
    ) == "token_confusion"
    ok_auto, _cls = should_trigger_auto_improve(complaint)
    assert ok_auto is True

    res = improve_prompt(complaint, cwd=REPO_ROOT, use_helper=False)
    assert res.status == "improved"

    tasks_joined = "\n".join(res.slots["tugas"]).lower()
    assert "usage.jsonl" in tasks_joined
    assert "debug.jsonl" in tasks_joined
    assert "label" in tasks_joined and "drop" in tasks_joined
    assert "harga token uncached" in tasks_joined
    assert "denominator" in tasks_joined
    assert "injeksi hook" in tasks_joined
    assert "shaping_config.json" in tasks_joined
    assert "kriteria kualitas output terukur" in tasks_joined
    assert "inspeksi file relevan" not in tasks_joined

    # Facts must be relevant, compact (no 800+ char giant bullets), and free of unrelated subsystem noise
    fact_lines = [
        f for f in res.slots["konteks"]
        if not f.startswith(("Git: ", "Commit terakhir: "))
    ]
    assert fact_lines, "Expected at least one relevant audit fact"
    for f in fact_lines:
        assert len(f) <= 420, f"Fact bullet still giant ({len(f)} chars): {f[:120]}"
    facts_joined = "\n".join(fact_lines)
    for noise in (
        "Prompt Improvement Tahap",
        "Subagent Lock",
        "Disiplin kerja",
        "Web relay dibuang",
        "Supervisor",
    ):
        assert noise not in facts_joined, f"Unrelated noise fact leaked: {noise}"

    # Bukti lulus must have measurable before-vs-after criteria
    bukti_joined = "\n".join(res.slots["bukti_lulus"]).lower()
    assert "sebelum vs sesudah" in bukti_joined
    assert "usage.jsonl" in bukti_joined
    assert "denominator" in bukti_joined
    assert "pytest" in bukti_joined

    # Compact mode (native auto) must stay < 1400 chars and include concise measurable BUKTI LULUS
    res_compact = improve_prompt(complaint, cwd=REPO_ROOT, use_helper=False, compact=True)
    assert len(res_compact.improved) < 1400
    assert "BUKTI LULUS:" in res_compact.improved
    assert "FORMAT LAPORAN" not in res_compact.improved


def test_llm_slot_allows_ordered_plan_without_citations_and_rejects_vague_bukti_lulus() -> None:
    """Helper may propose specific ordered steps without file:line citations (including shaping_config.json),
    while the gate rejects vague unmeasurable bukti_lulus ('meningkat sesuai ekspektasi') and fabricated refs.
    """
    from frostbyte.prompt_improve import summarize_rejection_meta

    complaint = (
        "Di project frostbyte ini saya merasa token masih boros "
        "dan AI seperti kurang berkualitas dalam mengerjakan"
    )

    def _helper(_p: str) -> dict:
        return {
            "text": json.dumps({
                "tujuan": "Audit pemborosan token dan penurunan kualitas output AI di FrostByte berbasis log nyata.",
                "konteks": [],
                "batasan": [],
                "tugas": [
                    "Tahap 1: agregasi label cache drop dan harga token uncached di usage.jsonl dan debug.jsonl terhadap denominator panggilan normal.",
                    "Tahap 2: audit ukuran injeksi hook per turn di hook.py dan batas shaping di shaping_config.json.",
                    "Tahap 3: verifikasi modul palsu src/frostbyte/phantom_99.py agar tidak bocor.",
                ],
                "bukti_lulus": [
                    "Kualitas jawaban AI meningkat sesuai ekspektasi.",
                    "Token menjadi lebih efisien dan lebih berkualitas.",
                    "Tabel sebelum vs sesudah dari usage.jsonl menunjukkan token uncached per label drop turun dan 0 konflik instruksi.",
                ],
                "keraguan_typo": [],
            }),
            "prompt_tokens": 310,
            "output_tokens": 130,
            "latency_ms": 280,
        }

    res = improve_prompt(complaint, cwd=REPO_ROOT, slot_filler=_helper, use_helper=True)
    assert res.status == "improved"
    assert res.helper_used is True

    tasks_joined = "\n".join(res.slots["tugas"])
    assert "Tahap 1:" in tasks_joined and "usage.jsonl" in tasks_joined
    assert "Tahap 2:" in tasks_joined and "shaping_config.json" in tasks_joined
    assert "phantom_99.py" not in tasks_joined

    bukti_joined = "\n".join(res.slots["bukti_lulus"])
    assert "sesuai ekspektasi" not in bukti_joined.lower()
    assert "lebih berkualitas" not in bukti_joined.lower()
    assert "sebelum vs sesudah" in bukti_joined.lower()

    reasons = [m["reason"] for m in summarize_rejection_meta(res.rejected_items)]
    assert "unmeasurable_criterion" in reasons
    assert any(r.startswith("fabricated_ref:") for r in reasons)


def test_trivial_typo_noise_rejects_dianggap_sebagai_typo() -> None:
    from frostbyte.prompt_improve import PromptEvidence, validate_and_merge_slots

    ev = PromptEvidence(mode="repo_with_memory", cwd=".")
    det = {
        "tujuan": "Mengaudit pemborosan token.",
        "konteks": [],
        "batasan": [],
        "tugas": [],
        "bukti_lulus": [],
        "keraguan_typo": [],
    }
    raw_json = json.dumps({
        "keraguan_typo": [
            "Penggunaan kata 'tken' pada prompt pengguna dianggap sebagai typo untuk kata 'token'."
        ]
    })
    merged, stats = validate_and_merge_slots("tken masih boros", ev, det, raw_json)
    assert merged["keraguan_typo"] == []
    assert any(r["reason"] == "trivial_typo_noise" for r in stats["rejected_items"])


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)


def test_prompt_improve_uses_request_workspace_cwd_not_proxy_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MITM Auto Prompt Polish must never leak proxy os.getcwd() or proxy MEMORY.md into another workspace."""
    from frostbyte.mitm_pipeline import MitmPipeline
    import frostbyte.prompt_improve as pi

    # Proxy cwd is a FrostByte-like repo with MEMORY.md
    proxy_repo = tmp_path / "Super RTK"
    proxy_repo.mkdir()
    _init_git_repo(proxy_repo)
    (proxy_repo / "pyproject.toml").write_text("[project]\nname = 'frostbyte'\n", encoding="utf-8")
    (proxy_repo / "MEMORY.md").write_text(
        "# AntigravityFrostByte (`frostbyte`) - Project Memory\n"
        "- Status: `python -m pytest -q`, 1158 passed.\n",
        encoding="utf-8",
    )

    # Actual IDE workspace is a completely different .NET / C repo without MEMORY.md
    other_repo = tmp_path / "NSI-AD24_NEO1_SYS"
    other_repo.mkdir()
    _init_git_repo(other_repo)
    (other_repo / "DigitizerCSW.cs").write_text("public class DigitizerCSW {}\n", encoding="utf-8")

    monkeypatch.chdir(proxy_repo)
    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "auto")

    seen_helper_prompts: list[str] = []

    def _fake_polish(prompt_text: str, **kwargs):
        seen_helper_prompts.append(prompt_text)
        return {
            "text": json.dumps({
                "needs_polish": True,
                "polished": "Pelajari project ini dan periksa DigitizerCSW.cs.",
                "typo_fixes": ["plajari -> pelajari"],
            }),
            "prompt_tokens": 95,
            "output_tokens": 24,
            "latency_ms": 50,
        }

    monkeypatch.setattr(pi, "call_prompt_polish_helper", _fake_polish)

    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    wrapper = {
        "systemInstruction": {
            "parts": [
                {
                    "text": (
                        "<user_information>\n"
                        "The USER's OS version is windows.\n"
                        "Active Workspaces:\n"
                        f"- {other_repo}\n"
                        f"Command Working Directory: {other_repo}\n"
                        "</user_information>"
                    )
                }
            ]
        }
    }
    contents = [
        {
            "role": "user",
            "parts": [
                {
                    "text": (
                        "<USER_REQUEST>\n"
                        "coba plajari project ini dan periksa DigitizerCSW.cs bang\n"
                        "</USER_REQUEST>"
                    )
                }
            ],
        }
    ]
    changed = pipe._apply_prompt_improve_supplement(
        contents,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={},
        body={},
        wrapper=wrapper,
        session_key=("s_other_ws",),
        fb_sid="fb_other_ws",
    )
    assert changed is True
    assert len(seen_helper_prompts) == 1
    assert "AntigravityFrostByte" not in seen_helper_prompts[0]
    assert "pyproject.toml" not in seen_helper_prompts[0]
    injected = contents[0]["parts"][1]["text"]
    assert "AntigravityFrostByte" not in injected
    assert "pyproject.toml" not in injected
    assert "1158 passed" not in injected
    assert "DigitizerCSW.cs" in injected


def test_prompt_improve_blocks_cwd_fallback_on_workspace_snapshot_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When [Workspace Snapshot] mismatches proxy cwd, MITM polish_only sends zero proxy MEMORY.md context."""
    from frostbyte.mitm_pipeline import MitmPipeline
    import frostbyte.prompt_improve as pi

    proxy_repo = tmp_path / "Super RTK"
    proxy_repo.mkdir()
    _init_git_repo(proxy_repo)
    (proxy_repo / "MEMORY.md").write_text(
        "# AntigravityFrostByte (`frostbyte`) - Project Memory\n"
        "- Status: `python -m pytest -q`, 1158 passed.\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(proxy_repo)
    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "auto")

    seen_prompts: list[str] = []

    def _fake_polish(prompt_text: str, **kwargs):
        seen_prompts.append(prompt_text)
        return {
            "text": json.dumps({
                "needs_polish": True,
                "polished": "Pelajari project ini dan audit struktur kodenya.",
                "typo_fixes": ["plajari -> pelajari"],
            }),
            "prompt_tokens": 90,
            "output_tokens": 22,
            "latency_ms": 45,
        }

    monkeypatch.setattr(pi, "call_prompt_polish_helper", _fake_polish)

    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    contents = [
        {
            "role": "user",
            "parts": [
                {
                    "text": (
                        "<SYSTEM_MESSAGE>\n"
                        "[Workspace Snapshot: NSI-AD24_NEO1_SYS]\n"
                        "</SYSTEM_MESSAGE>\n"
                        "<USER_REQUEST>\n"
                        "coba plajari project ini dan audit struktur kodenya bang\n"
                        "</USER_REQUEST>"
                    )
                }
            ],
        }
    ]
    changed = pipe._apply_prompt_improve_supplement(
        contents,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={},
        body={},
        wrapper={},
        session_key=("s_mismatch_snap",),
        fb_sid="fb_mismatch_snap",
    )
    assert changed is True
    assert len(seen_prompts) == 1
    assert "AntigravityFrostByte" not in seen_prompts[0]
    injected = contents[0]["parts"][1]["text"]
    assert "AntigravityFrostByte" not in injected
    assert "1158 passed" not in injected
    assert pi.PROMPT_POLISH_HEADER in injected


def test_prompt_improve_non_frostbyte_repo_skips_frostbyte_audit_templates(
    tmp_path: Path,
) -> None:
    """Non-FrostByte repos must never receive FrostByte-specific audit task templates (usage.jsonl/shaping_config.json)."""
    other_repo = tmp_path / "NSI-AD24_NEO1_SYS"
    other_repo.mkdir()
    _init_git_repo(other_repo)
    (other_repo / "DigitizerCSW.cs").write_text("public class DigitizerCSW {}\n", encoding="utf-8")

    res = improve_prompt(
        "audit kualitas output dan pemborosan token di project ini",
        cwd=other_repo,
        use_helper=False,
        compact=True,
    )
    assert "usage.jsonl" not in res.improved
    assert "shaping_config.json" not in res.improved
    assert "mitm_pipeline.py" not in res.improved


def test_exploration_prompt_compact_is_flexible_and_rejects_seratus_persen_quota(
    tmp_path: Path,
) -> None:
    """Short exploration prompts ('Pelajari project ini') must stay flexible without rigid quotas or 'MEMORY.md: tidak ditemukan' noise."""
    other_repo = tmp_path / "NSI-AD24_NEO1_SYS"
    other_repo.mkdir()
    _init_git_repo(other_repo)
    (other_repo / "DigitizerCSW.cs").write_text("public class DigitizerCSW {}\n", encoding="utf-8")

    def _rigid_helper(_p: str) -> dict:
        return {
            "text": json.dumps({
                "tujuan": "Mempelajari struktur proyek berdasarkan peta repositori dan file nyata.",
                "konteks": [],
                "batasan": [],
                "tugas": [
                    "Meninjau struktur direktori tingkat atas dan dokumen konfigurasi utama di repositori.",
                    "Memetakan komponen utama seperti DigitizerCSW.cs beserta alur kerjanya.",
                ],
                "bukti_lulus": [
                    "Tersedia laporan ringkasan pemahaman proyek dengan tingkat kelengkapan seratus persen.",
                ],
                "keraguan_typo": [],
            }),
            "prompt_tokens": 180,
            "output_tokens": 90,
            "latency_ms": 120,
        }

    res = improve_prompt(
        "Pelajari project ini",
        cwd=other_repo,
        slot_filler=_rigid_helper,
        use_helper=True,
        compact=True,
    )
    assert res.status == "improved"
    assert "seratus persen" not in res.improved.lower()
    assert "BUKTI LULUS:" not in res.improved
    assert "MEMORY.md: tidak ditemukan" not in res.improved
    assert "checklist opsional" in res.improved
    assert any(r["reason"] == "unmeasurable_criterion" for r in res.rejected_items)

    # Repo WITH MEMORY.md mentioning 'workspace' in a narrow bullet must NOT inject that narrow fact
    # into a general onboarding prompt like 'Pelajari project di workspace ini'.
    (other_repo / "MEMORY.md").write_text(
        "# Memory\n"
        "- **Narrow detail**: `batch_tools.py` detects `[Workspace Snapshot]` `Stack:` line for .NET/C.\n",
        encoding="utf-8",
    )
    res_ws = improve_prompt(
        "Pelajari project di workspace ini",
        cwd=other_repo,
        use_helper=False,
        compact=True,
    )
    assert res_ws.status == "improved"
    assert "batch_tools.py" not in res_ws.improved
    assert "Workspace Snapshot" not in res_ws.improved


def test_classify_prompt_skips_harness_retry_and_idiomatic_bikin_halu_question() -> None:
    """Harness token-limit retry notices and conversational 'bikin halu ?' questions must be skipped."""
    from frostbyte.prompt_improve import should_trigger_auto_improve

    harness_retry = (
        "Error: A response attempt was discarded because its combined reasoning and output exceeded the output token limit\n"
        "Please keep your reasoning and response shorter\n"
        "Retries remaining: 3"
    )
    ok_retry, cls_retry = should_trigger_auto_improve(harness_retry)
    assert ok_retry is False
    assert cls_retry.reason == "synthetic_context_message"

    conv_q = "pakai frostbyte enak gak bang ? apakah bikin halu ?"
    ok_q, cls_q = should_trigger_auto_improve(conv_q)
    assert ok_q is False
    assert cls_q.action == "skip_pure_question"

    for explore_q in ("pelajari project ini", "Pelajari project di workspace ini"):
        ok_e, cls_e = should_trigger_auto_improve(explore_q)
        assert ok_e is False
        assert cls_e.action == "skip_exploration_only"


def test_small_model_selective_and_concise_prompt_improver(tmp_path: Path) -> None:
    """Small-model safeguards: skip non-repo chat/opinion/rating/casual continuation & already-clear prompts; keep compact auto output to 1-3 concise lines."""
    from frostbyte.prompt_improve import should_trigger_auto_improve

    for non_tech in [
        "lanjut bang, tadi kuota hasbi terus ganti akun",
        "menurutmu lebih bagus warna biru atau hijau untuk tema poster?",
        "kasih nilai 1 sampai 10 buat kalimat slogan ini",
        "mau konfirmasi aja, besok jadwal libur nasional kan",
        "halo bang selamat malam, sehat selalu ya",
        "berarti tinggal hapus duplikasi di AGENTS.md aja ya?",
        "tinggal 1 ini aja berarti ya ?\nPR paling nyata dari feedback dia cuma satu: cek apakah teks rules/policy bisa diringkas lagi (hapus duplikasi dengan global rules).",
        "tanggapanmu bang tentang model kecil rewel ini:\nOutput tool tetap bersih dan 0 halu.",
    ]:
        ok, cls = should_trigger_auto_improve(non_tech)
        assert ok is False, f"Expected skip for: {non_tech} (got {cls})"

    already_clear = (
        "Kerjakan perubahan berikut secara berurutan:\n"
        "1. Ubah batas `header_reserve` di `src/frostbyte/condenser.py` menjadi 160.\n"
        "2. Tambahkan sinyal `truncated:` di `src/frostbyte/tail_condenser.py`.\n"
        "3. Jalankan `pytest -q tests/test_condenser.py` sampai hijau."
    )
    ok_clear, cls_clear = should_trigger_auto_improve(already_clear)
    assert ok_clear is False
    assert cls_clear.action == "skip_already_clear"

    res_compact = improve_prompt(
        "perbaiki strip clixml di condenser.py supaya tag Objs inline ikut bersih",
        cwd=REPO_ROOT,
        use_helper=False,
        compact=True,
    )
    assert res_compact.status == "improved"
    compact_lines = [ln for ln in res_compact.improved.splitlines() if ln.strip()]
    assert 1 <= len(compact_lines) <= 4
    assert "PROMPT ASLI" not in res_compact.improved
    assert "Melakukan inspeksi repositori" not in res_compact.improved


def test_helper_llm_can_veto_confirmation_or_discussion_prompt(tmp_path: Path) -> None:
    """flash-lite helper returning should_improve=false skips injection in auto mode, while allow_helper_veto=False (++ override) still improves."""
    prompt = "Perbaiki atau biarkan saja aturan AGENTS.md ini, menurutmu lebih aman yang mana"

    def _veto_helper(_p: str) -> dict[str, Any]:
        assert '"should_improve": bool' in _p
        return {
            "text": json.dumps({
                "should_improve": False,
                "skip_reason": "confirmation_question",
                "tujuan": "",
                "konteks": [],
                "batasan": [],
                "tugas": [],
                "bukti_lulus": [],
                "keraguan_typo": [],
            }),
            "prompt_tokens": 120,
            "output_tokens": 24,
            "latency_ms": 180,
        }

    res_auto = improve_prompt(
        prompt,
        cwd=tmp_path,
        slot_filler=_veto_helper,
        use_helper=True,
        compact=True,
        allow_helper_veto=True,
    )
    assert res_auto.status == "skipped"
    assert res_auto.action == "skip_helper_veto"
    assert res_auto.reason == "helper_veto:confirmation_question"
    assert res_auto.helper_used is True
    assert res_auto.improved == prompt

    res_forced = improve_prompt(
        prompt,
        cwd=tmp_path,
        slot_filler=_veto_helper,
        use_helper=True,
        compact=False,
        allow_helper_veto=False,
    )
    assert res_forced.status == "improved"
    assert res_forced.action == "improve"


def test_file_creation_intent_does_not_emit_missing_path_ragu_and_skips_simple_doc_creation(tmp_path: Path) -> None:
    from frostbyte.prompt_improve import (
        PromptEvidence,
        detect_ambiguous_typos,
        should_trigger_auto_improve,
    )

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    ev = PromptEvidence(mode="repo_no_memory", cwd=str(tmp_path), known_files=["src/app.py"])

    # 1. File creation intent must NOT trigger "[RAGU] Path ... tidak ditemukan di repo"
    for create_prompt in (
        "pelajari dan buatkan memory.md untuk project ini bang",
        "create docs/setup_guide.md for this repo",
        "tambahkan file .cbmignore untuk repo ini",
        "bikin config_local.yaml baru di root",
    ):
        warnings = detect_ambiguous_typos(create_prompt, ev)
        assert not any("tidak ditemukan" in w for w in warnings), f"False alarm for {create_prompt!r}: {warnings}"

    # 2. Non-creation reference to missing path still flags [RAGU]
    edit_warnings = detect_ambiguous_typos("perbaiki bug di src/typo_fil.py", ev)
    assert any("src/typo_fil.py" in w and "tidak ditemukan" in w for w in edit_warnings)

    # 3. Short unambiguous standard doc creation prompt skips auto prompt_improve
    ok, cls = should_trigger_auto_improve("pelajari dan buatkan memory.md untuk project ini bang")
    assert ok is False
    assert cls.action == "skip_already_clear"
    assert cls.reason == "simple_clear_doc_creation"


def test_auto_polish_pregate_rules_and_secret_block() -> None:
    from frostbyte.prompt_improve import should_trigger_auto_polish

    # Short clean confirmations from whitelist skip at 0 ms
    for clean_ack in ("ya", "oke", "ok", "lanjut", "gas", "sip", "lanjutkan yang tadi", "sudah selesai ?"):
        ok, reason = should_trigger_auto_polish(clean_ack)
        assert ok is False, clean_ack
        assert reason == "clean_confirmation"

    # Short prompts WITH typos must NOT be skipped
    for short_typo in ("tulis di caht", "baca caht", "perbaki ini", "tunggu, tiadk jalan"):
        ok, reason = should_trigger_auto_polish(short_typo)
        assert ok is True, short_typo
        assert reason == "auto_polish"

    # Slash commands skip in auto, but force=True overrides
    assert should_trigger_auto_polish("/compact") == (False, "slash_command")
    assert should_trigger_auto_polish("/compact", force=True) == (True, "explicit_prefix")

    # Secrets are ALWAYS blocked, even with force=True (++)
    secret_prompt = "cek token ini Authorization: Bearer sk-1234567890abcdefghijklmnop"
    assert should_trigger_auto_polish(secret_prompt, force=False) == (False, "secret_or_credential")
    assert should_trigger_auto_polish(secret_prompt, force=True) == (False, "secret_or_credential")

    # Long structured / code-heavy / >1200 prompts skip in auto, force=True overrides
    long_struct = "\n".join(f"- item {i}: " + ("x" * 120) for i in range(8))
    assert len(long_struct) > 800
    assert should_trigger_auto_polish(long_struct)[0] is False
    assert should_trigger_auto_polish(long_struct, force=True) == (True, "explicit_prefix")

    stack_trace = "Traceback (most recent call last):\n  File \"app.py\", line 12, in main\n    raise ValueError('boom')"
    assert should_trigger_auto_polish(stack_trace) == (False, "code_or_log_paste")


def test_validate_polished_prompt_fidelity_and_safety_guards() -> None:
    from frostbyte.prompt_improve import validate_polished_prompt

    orig = (
        "cek bug di src/frostbyte/mitm_pipeline.py::MitmPipeline pada `L10-L20` "
        "dengan flag --no-mcp env FROSTBYTE_PROMPT_IMPROVE v1.9.0 lihat https://example.com/docs "
        "karean headshoot macet"
    )

    # 1. Valid polish preserving every critical token verbatim
    ok, pol, fixes, reason = validate_polished_prompt(
        orig,
        {
            "needs_polish": True,
            "polished": (
                "Cek bug di src/frostbyte/mitm_pipeline.py::MitmPipeline pada `L10-L20` "
                "dengan flag --no-mcp env FROSTBYTE_PROMPT_IMPROVE v1.9.0 lihat https://example.com/docs "
                "karena Head-Shot macet."
            ),
            "typo_fixes": ["karean -> karena", "headshoot -> Head-Shot"],
        },
    )
    assert ok is True
    assert reason == "ok"
    assert fixes == ["karean -> karena", "headshoot -> Head-Shot"]
    assert "Head-Shot" in pol

    # 2. needs_polish=False -> rejected as not_needed
    ok, _, _, reason = validate_polished_prompt(orig, {"needs_polish": False, "polished": "ignored"})
    assert ok is False and reason == "not_needed"

    # 3. Trivial whitespace/punctuation diff -> rejected
    ok, _, _, reason = validate_polished_prompt("tulis di chat", {"needs_polish": True, "polished": "Tulis di chat."})
    assert ok is False and reason == "trivial_diff"

    # 4. Excessive length expansion -> rejected
    ok, _, _, reason = validate_polished_prompt("perbaki caht", {"needs_polish": True, "polished": "Perbaiki chat " + ("panjang " * 40)})
    assert ok is False and reason == "excessive_expansion"

    # 5. Inventing a new path or URL -> rejected
    ok, _, _, reason = validate_polished_prompt(
        "perbaki caht",
        {"needs_polish": True, "polished": "Perbaiki chat di src/fake_file.py"},
    )
    assert ok is False and reason == "introduced_new_path"
    ok, _, _, reason = validate_polished_prompt(
        "perbaki caht",
        {"needs_polish": True, "polished": "Perbaiki chat lihat https://evil.test/x"},
    )
    assert ok is False and reason == "introduced_new_url"

    # 6. Dropping any preserved token (backtick / flag / env / number / qualname / URL) -> rejected
    base_good = (
        "Cek bug di src/frostbyte/mitm_pipeline.py::MitmPipeline pada `L10-L20` "
        "dengan flag --no-mcp env FROSTBYTE_PROMPT_IMPROVE v1.9.0 lihat https://example.com/docs "
        "karena Head-Shot macet."
    )
    for token, expected_reason in (
        ("`L10-L20`", "dropped_backtick"),
        ("--no-mcp", "dropped_cli_flag"),
        ("FROSTBYTE_PROMPT_IMPROVE", "dropped_env_var"),
        ("v1.9.0", "dropped_number"),
        ("https://example.com/docs", "dropped_url"),
    ):
        broken = base_good.replace(token, "REMOVED")
        ok, _, _, reason = validate_polished_prompt(orig, {"needs_polish": True, "polished": broken})
        assert ok is False and reason == expected_reason, (token, reason)


def test_call_prompt_polish_helper_payload_schema_and_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.request
    import frostbyte.prompt_improve as pi

    captured: dict[str, object] = {}
    usage_events: list[dict] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self) -> bytes:
            return json.dumps({
                "response": {
                    "modelVersion": "gemini-3.5-flash-lite",
                    "candidates": [{"content": {"parts": [{"text": json.dumps({"needs_polish": True, "polished": "Tulis di chat.", "typo_fixes": ["caht -> chat"]})}]}}],
                    "usageMetadata": {"promptTokenCount": 88, "candidatesTokenCount": 19},
                }
            }).encode("utf-8")

    class _FakeOpener:
        def open(self, req, timeout=None):
            captured["url"] = req.full_url
            captured["timeout"] = timeout
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: _FakeOpener())

    out = pi.call_prompt_polish_helper(
        pi.build_prompt_polish_prompt("tulis di caht"),
        upstream_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
        headers={"authorization": "Bearer secret-do-not-log"},
        wrapper_template={"project": "p1", "requestType": "agent"},
        record_usage=usage_events.append,
    )
    assert captured["timeout"] == 3.0
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["model"] == "gemini-3.5-flash-lite"
    gen_cfg = body["request"]["generationConfig"]
    assert gen_cfg["maxOutputTokens"] == 256
    assert gen_cfg["responseMimeType"] == "application/json"
    assert set(gen_cfg["responseSchema"]["properties"].keys()) == {"needs_polish", "polished", "typo_fixes"}
    assert gen_cfg["thinkingConfig"] == {"thinkingLevel": "LOW"}
    assert out["prompt_tokens"] == 88 and out["output_tokens"] == 19
    assert len(usage_events) == 1 and usage_events[0]["turn_kind"] == "prompt_polish"


def test_mitm_prompt_polish_kill_switch_versioned_cache_and_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import frostbyte.prompt_improve as pi
    from frostbyte.generation_shaper import save_shaping_config
    from frostbyte.mitm_pipeline import MitmPipeline

    mitm_dir = tmp_path / "mitm"
    save_shaping_config(mitm_dir, {"prompt_improve_mode": "auto", "prompt_improve_model": "gemini-3.5-flash-lite"})

    seen_models: list[str] = []

    def _fake_polish(prompt_text: str, **kwargs):
        mdl = str(kwargs.get("model") or "")
        seen_models.append(mdl)
        if "sudah rapi" in prompt_text:
            return {"text": json.dumps({"needs_polish": False, "polished": "", "typo_fixes": []}), "prompt_tokens": 70, "output_tokens": 10, "latency_ms": 35}
        return {
            "text": json.dumps({
                "needs_polish": True,
                "polished": f"Tulis di chat sekarang ({mdl}).",
                "typo_fixes": ["caht -> chat"],
            }),
            "prompt_tokens": 85,
            "output_tokens": 20,
            "latency_ms": 55,
        }

    monkeypatch.setattr(pi, "call_prompt_polish_helper", _fake_polish)

    # 1. FROSTBYTE_PROMPT_IMPROVE=off is an unconditional kill-switch even when shaping_config has auto
    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "off")
    pipe = MitmPipeline(mitm_dir=mitm_dir)
    c_kill = [{"role": "user", "parts": [{"text": "<USER_REQUEST>\ntulis di caht\n</USER_REQUEST>"}]}]
    assert pipe._apply_prompt_improve_supplement(
        c_kill,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={},
        body={},
        wrapper={},
        session_key=("s_pol",),
        fb_sid="sid_pol",
    ) is False
    assert seen_models == []

    # 2. Remove kill-switch -> auto polish runs, injects 1-line supplement, logs telemetry
    monkeypatch.delenv("FROSTBYTE_PROMPT_IMPROVE", raising=False)
    c1 = [{"role": "user", "parts": [{"text": "<USER_REQUEST>\ntulis di caht\n</USER_REQUEST>"}]}]
    assert pipe._apply_prompt_improve_supplement(
        c1,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={},
        body={},
        wrapper={},
        session_key=("s_pol",),
        fb_sid="sid_pol",
    ) is True
    assert seen_models == ["gemini-3.5-flash-lite"]
    pinned_block = c1[0]["parts"][1]["text"]
    assert pi.PROMPT_POLISH_HEADER in pinned_block
    assert "caht -> chat" in pinned_block

    # 3. Change model mid-session -> historical msg[0] re-applies exact pinned bytes (0 prefix cache bust!),
    #    while new tail turn evaluates under the new model!
    save_shaping_config(mitm_dir, {"prompt_improve_mode": "auto", "prompt_improve_model": "gemini-2.5-flash-lite"})
    c2 = [
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\ntulis di caht\n</USER_REQUEST>"}]},
        {"role": "model", "parts": [{"text": "Siap."}]},
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\nprompt ini sudah rapi dan jelas\n</USER_REQUEST>"}]},
    ]
    assert pipe._apply_prompt_improve_supplement(
        c2,
        method="POST",
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent",
        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
        headers={},
        body={},
        wrapper={},
        session_key=("s_pol",),
        fb_sid="sid_pol",
    ) is True  # True because msg[0] was reapplied
    assert c2[0]["parts"][1]["text"] == pinned_block
    assert len(c2[2]["parts"]) == 1  # needs_polish=False -> 0 injection
    assert seen_models == ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite"]

    # 4. Verify structured log recorded both helper invocations for p50/p95 & hit-rate tracking
    log_path = mitm_dir / "prompt_improve_log.jsonl"
    assert log_path.exists()
    rows = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) == 2
    assert rows[0]["kind"] == "prompt_polish" and rows[0]["needs_polish"] is True and rows[0]["status"] == "polished"
    assert rows[1]["kind"] == "prompt_polish" and rows[1]["needs_polish"] is False and rows[1]["status"] == "skipped"



















