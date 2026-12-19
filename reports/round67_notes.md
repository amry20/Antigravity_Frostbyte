# Round 6–7 — Anti-anchoring, external verifier, role split, bench/accept

Quality Mode tetap opt-in (`FROSTBYTE_QUALITY_MODE=1`). Lean tidak berubah.

## Ronde 6

1. **Blind pre-analysis (anti-anchoring)**
   - QM: sebelum rencana executor ada, relay dipanggil sekali dengan prompt *independent first read* (goal + repo map saja; tanpa log/paket/rencana siapa pun).
   - Turn disimpan di `blind_analysis` (analysis, summary, 6 risiko) dan **tidak** mengubah vote/stance gate.
   - Brief executor menampilkan satu baris `Blind pre-analysis (relay, before your plan): ... | top risk: ...` supaya divergence terlihat.
   - Routing QM: `web_relay` dipilih pertama saat `blind_analysis` kosong; setelahnya `main` menulis rencana.

2. **External verifier** (`frostbyte verify --sid X --cmd "..."`)
   - Menjalankan perintah **nyata** lewat runner (tercatat di ledger), menyimpan `external_verification` = {cmd, exit_code, ok, ts, tail}.
   - Brief menampilkan `External verifier: PASS/FAIL exit=N (cmd)`.
   - Bukan lagi klaim model: exit code berasal dari eksekusi.

3. **Pemisahan peran (QM)**
   - Relay: `ARCHITECT + ADVERSARY` (mencari cacat yang model tunggal lewatkan).
   - Helper: `RETRIEVER & Fact Checker` — tidak menandatangani, tidak menahan gate, tidak menaikkan confidence orang lain.
   - Helper juga tidak lagi mendapat floor hanya untuk sign-off (QM).

## Ronde 7

4. **`frostbyte accept` — definition-of-done verifier**
   - Syarat: (a) plan `approved`, (b) tidak ada objection fresh, (c) manifest punya `tests/changes/unfinished`, (d) perintah test **dijalankan** dan exit 0.
   - Jika lolos → `accepted_at` + `accept_report`; jika gagal → daftar check yang merah, tidak ada `accepted_at`.
   - Ini penentu akhir yang diminta kritik: bukan confidence, tapi eksekusi.

5. **`frostbyte bench` — dry-run budget benchmark**
   - Input `{"tasks":[{"id","goal"}]}`; output `reports/bench_report.json` berisi per task: `repo_map_chars`, `blind_prompt_chars`, `relay_full_prompt_chars`, `brief_chars`, `gate_first_chars`, `gate_repeat_chars`, plus rata-rata.
   - Tidak memanggil LLM; mengukur biaya prompt sebelum percobaan live.

## Verifikasi

- `python -m pytest -q` → **1.114 passed** (8 test baru di `tests/test_quality_round6.py`).
- Test mencakup: blind turn dipilih sekali lalu `main`, blind prompt tidak memuat rencana aktor lain, role ARCHITECT+ADVERSARY, `verify` merekam exit nyata + muncul di brief, `accept` lolos saat test exit 0 dan gagal saat exit 1, bench menulis report dengan gate repeat < gate first.

## Belum

- Benchmark **vs single model kuat** (butuh relay live + rubric buta) belum dijalankan; yang ada baru harness-nya.
- Keragaman model keluarga belum bisa dipaksa (relay & helper sama-sama Gemini); yang dipisah baru peran + tier.
- `accept` belum dipanggil otomatis oleh hook; saat ini alat manual/CLI (bisa dijadikan syarat di ronde berikut).
- `verify`/`accept` berjalan di workspace board; perintah destruktif tetap tunduk pada guard hook bila lewat hook, tidak bila dipanggil langsung via CLI.