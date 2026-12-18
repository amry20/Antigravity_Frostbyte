# Round 4 — Evidence authenticity, mid-check frequency, relay packet budget

Dikerjakan langsung (bukan lewat agen) setelah ronde 3. Semua angka dari probe lokal + `python -m pytest -q`.

## Perubahan

1. **Autentikasi bukti (`collab_blackboard.py`, `hook.py`)**
   - `hook._session_executed_cmds()` membaca ledger dan menerbitkan `debate_executed_cmds` (cap 12, exit 0, per sid).
   - `_empirical_evidence_present()` sekarang mewajibkan `evidence.kind=test` **cocok dengan perintah yang benar-benar dijalankan** (`_cmd_matches` menormalkan `python -m`, `.\`, kutip).
   - Efek: klaim `pytest -q tests/x.py` tanpa jejak ledger → `partially_resolved` (tetap memblokir); perintah yang memang jalan → `resolved`.
   - Fallback: bila board belum punya `debate_executed_cmds` (board lama), aturan lama (ref berbentuk perintah) dipakai agar tidak mengunci sesi historis.

2. **Frekuensi mid-check (`mitm_pipeline.py`)**
   - `need_periodic_helper` 5 → 10 tool turn. Pemeriksaan berbasis diff tetap instan.
   - Efek: panggilan helper periodik turun ~50%; panggilan relay mid-check tetap hanya saat diff berubah.

3. **Budget slice di packet relay (`collab_blackboard.format_debate_packet`)**
   - Body hanya untuk slice **aktif** (maks 2, `content[:600]`); sisanya handle `sha256 + len`.
   - Bila tidak ada slice aktif: satu body terbaru dipertahankan sebagai ground truth.
   - Efek terukur (3 slice @700): packet relay **2.591 → 1.200 char (−53,7%)**; dengan 1 slice aktif 1.268 char.
   - Executor tetap memakai `compact=True` (tanpa body) seperti ronde 3.

## Verifikasi

- `python -m pytest -q`: **1.098 passed**.
- Probe autentikasi: `claimed_only` → `partially_resolved`; `really_ran` → `resolved`.
- Test yang disesuaikan ke kontrak baru (bukan dilemahkan): `tests/test_thinking_engineers.py` (slice non-aktif kini handle), `tests/test_round3_leak_closure.py` (relay tidak lagi mengirim semua body; gate < 3k).

## Belum

- Boilerplate gate `STEP 1/2` ~2,2 KB pada perubahan state masih utuh.
- Panggilan relay mid-check (saat diff berubah) belum digabung dengan post-fix review.
- Biaya hop tambahan bila relay meminta ulang slice yang kini jadi handle belum diukur end-to-end.