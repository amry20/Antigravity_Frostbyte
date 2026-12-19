# Round 8 — QM benchmark vs single strong model + mandatory `accept`

## 1. Benchmark (live, blind-scored)

- Harness: `scripts/bench_quality_live.py` (resumable). Raw results: `reports/bench_qm_vs_single.jsonl`.
- 10 tugas nyata (instrumentasi token, dedupe slice, merge mid-check, gate boilerplate, accept gate, failure ledger, helper retrieval-only, mid-check frequency, cap slices, bench live).
- Arm A (baseline): **satu** panggilan relay `thinking/high`, goal + repo map.
- Arm B (QM-sim): relay `thinking/high` blind read → rencana `thinking/high` → tantangan adversarial `pro/medium` (3 panggilan). Tidak ada Main IDE/helper/eksekusi di harness ini — jadi ini proxy QM, bukan produk penuh.
- Penilaian: judge `pro/medium`, output dianonimkan, urutan A/B diacak per task, rubrik correctness/specificity/risk.

**Hasil (10 task, 5.300 detik total, rata-rata 530 s/task):**

| Metrik | Angka |
|---|---|
| Judge valid (JSON skor) | 4 / 10 |
| Judge gagal (timeout/failed) | 6 / 10 → tercatat `tie`/unscored |
| Pemenang pada judgment valid | **baseline 4, QM 0** |
| Skor contoh | t02: 3/4/4 vs 5/4/4 (baseline unggul correctness) |

**Kesimpulan jujur:** pada sampel yang berhasil dinilai, menambah dua panggilan relay (blind + tantangan) **tidak** mengalahkan satu panggilan model kuat; output QM lebih panjang tapi dinilai kurang tepat/ringkas. Ini konsisten dengan kritik engineer: jumlah panggilan bukan pengganti konteks/independensi — dan harness ini belum menjalankan QM penuh (tanpa eksekutor, helper, verifikasi).

Batasan pengukuran: 60% judge gagal karena sidecar timeout (curl 28) walau sudah retry; QM-sim tidak menyertakan Main IDE; output dipotong 3500 char untuk judge; tidak ada dua penilai independen.

## 2. `frostbyte accept` sekarang wajib

- **Gate commit** (`hook._check_git_commit_consensus_lock`): `git commit` diblokir bila ada kerja (`plan_hash`/`modified_files`/`requires_post_review`) tetapi `accepted_at` kosong. Alasannya menyertakan perintah `frostbyte accept --sid … --tests-cmd "…"`.
- **Escape hatch**: `escalation_flag` (dan `FROSTBYTE_BYPASS`) tetap membuka, sesuai konvensi yang ada.
- **Brief**: menampilkan `Definition of done: NOT VERIFIED …` saat plan approved, dan `ACCEPTED at …` setelah lolos.
- **`accept`** sendiri: cek plan approved + tidak ada objection fresh + manifest key + **menjalankan test sampai exit 0**; hanya kalau semua lolos `accepted_at` ditulis.

## Verifikasi

- `python -m pytest -q` → **1.114 passed** (test commit gate diubah: consensus saja kini ditolak, `accepted_at` membuka; ditambah test `accept` lolos/gagal).
- Benchmark dijalankan dengan sidecar hidup; log tiap task tersimpan (termasuk `judge_raw` bila gagal).

## Langkah berikut (kalau ingin hasil benchmark yang valid)

1. Judge dibuat tahan timeout: `fast` + dua penilai, atau `pro` dengan output ≤2000 char; simpan skor per penilai.
2. Sertakan eksekutor + helper pada arm QM agar yang diuji memang produknya, bukan proxy.
3. Rubrik menilai keputusan (root cause, bukti yang membedakan hipotesis), bukan panjang; tanpa itu judge cenderung menghukum output panjang.
4. Ulangi saat relay sehat (tanpa `curl 28`), target ≥8/10 judgment valid.