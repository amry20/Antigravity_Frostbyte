# Benchmark FrostByte v2 — Laporan Final (10 tugas)

Tanggal: 2026-12-19 (selesai 22:14 WIB)
Sumber: `reports/bench_v2.jsonl` (10 record), `reports/bench_v2.log`
Ringkasan script: `{"tasks": 10, "valid": 8, "valid_rate": 0.8, "wins": {"B": 3, "disagreement": 1, "A": 3, "C": 1}, "total_prompt_chars": 432758}`

## Vonis (aturan keputusan terkunci)

**Quality Mode tetap opt-in. Jangan jadikan default.**

Aturan terkunci mensyaratkan B (Quality Mode) mengalahkan A (model tunggal)
dan C (evidence+verifier). Syarat itu **tidak terpenuhi dan tidak teruji**:
tidak ada satu pun dari 10 tugas yang ketiga arm-nya lengkap.

- t01–t03: hanya B vs A yang terjudge; C gagal di ketiga tugas.
- t04, t05, t07, t08, t09: hanya A vs C yang terjudge; B gagal di kelimanya.
- t06 dan t10: invalid, tidak ada judge (hanya panggilan verifier C yang ok;
  arm C tetap invalid karena bergantung pada A yang gagal).

Jadi angka script "valid 8/10, B menang 3, A menang 3" menyesatkan bila dibaca
sebagai vonis 3-arm: `valid` di script hanya berarti >=2 arm ok dan judge
ter-parse. Valid rate 3-arm lengkap = **0/10**. Arm B lengkap hanya **3/10**,
dan **0/7** pada fase lanjutan t04–t10.

Cabang aturan lain juga tidak terbukti: C tidak pernah berhadapan dengan B
(jadi "C setara B" tidak teruji), dan A tidak mengalahkan B secara langsung
(A hanya mengalahkan C). Kesimpulan yang sah satu-satunya: **B belum lolos
syarat, QM tetap opt-in**, dan masalah utamanya saat ini reliabilitas,
bukan mutu jawaban B ketika ia berhasil jalan.

## Hasil per tugas

Skor judge = total 2 judge (masing-masing /25). Prompt chars: A = panggilan A,
C = panggilan verifier saja (inkremental, di luar A), B = jumlah percobaan
B-blind+B-plan+B-challenge+sintesis (termasuk panggilan gagal).

| Tugas | Winner script | Skor judge | A chars | C incr chars | B attempted chars | Catatan |
|---|---|---|---:|---:|---:|---|
| t01 | B | A 15/17, B 23/23 | 12.413 | 10.788 (gagal) | 40.826 | C gagal |
| t02 | B | A 19/17, B 20/23 | 10.128 | 11.001 (gagal) | 35.986 | C gagal |
| t03 | B | A 19/18, B 23/23 | 10.860 | 11.129 (gagal) | 37.644 | C gagal |
| t04 | disagreement | A 21/23, C 19/24 | 5.230 | 6.622 | 14.938 | B-blind + sintesis B gagal |
| t05 | A | A 23/23, C 20/20 | 11.731 | 6.966 | 20.569 | B-blind + B-challenge gagal |
| t06 | invalid | — | 12.849 (gagal) | 4.563 | 18.970 | A, B-plan, sintesis B gagal |
| t07 | C | A 18/18, C 21/23 | 11.246 | 6.924 | 16.518 | B-blind + B-plan gagal |
| t08 | A | A 24/25, C 18/19 | 11.003 | 7.089 | 20.679 | B-blind gagal |
| t09 | A | A 23/23, C 22/21 | 10.228 | 6.802 | 19.566 | B-blind + B-challenge gagal |
| t10 | invalid | — | 14.009 (gagal) | 4.556 | 20.925 | A, B-plan, sintesis B gagal |

## Skor

- **B vs A (t01–t03, thinking/high):** B menang 3/3, kedua judge sepakat.
  Rata-rata B 22,5/25 vs A 17,5/25. Ini sinyal mutu B yang nyata, tetapi
  hanya melawan A, di tier thinking/high, dan tanpa C.
- **A vs C (t04, t05, t07–t09, A pro/medium + verifier fast/low):**
  A menang 3, C menang 1, disagreement 1. Rata-rata A 22,1/25 vs C 20,7/25.
  Ablasi verifier versi ini tidak terbukti menaikkan mutu.
- Judge valid 16/16 pada 8 tugas yang terjudge; kegagalan benchmark ini
  bukan kegagalan judge, melainkan kegagalan arm.

## Token / prompt chars

Prompt chars adalah proksi token (token output tidak tercatat).

- Total panggilan arm: 432.758 chars; judge menambah 86.590 chars
  (total keseluruhan 519.348). Waktu tercatat total 7.802,6 detik
  (~130 menit lintas fase, termasuk timeout).
- Fase t01–t03: B 114.456 vs A 33.401 chars = **3,43x A** untuk keunggulan
  skor +5,0 poin rata-rata. Mutu naik, token jauh dari hemat.
- Fase t04–t10: B attempted 132.165 vs A 76.296 = 1,73x A, tetapi B tidak
  pernah lengkap, jadi rasio ini adalah biaya percobaan gagal, bukan biaya
  per jawaban B. A+C attempted 119.818 chars (1,57x A).
- Pada 5 tugas A vs C yang terjudge, verifier C menambah 34.403 chars di
  atas A 49.438 (+70%) dengan skor rata-rata lebih rendah dari A.

## Reliabilitas (temuan utama)

Ok-rate per panggilan:

| Panggilan | Tier | Ok |
|---|---|---:|
| A | thinking/high (t01–t03) | 3/3 |
| A | pro/medium (t04–t10) | 5/7 |
| C verifier | pro/medium (t01–t03) | 0/3 |
| C verifier | fast/low (t04–t10) | 7/7 |
| B-blind | thinking/high | 3/3 |
| B-blind | pro/medium | 2/7 |
| B-plan | thinking/high | 3/3 |
| B-plan | pro/medium | 4/7 |
| B-challenge | pro/medium | 8/10 |
| Sintesis B | thinking/high | 3/3 |
| Sintesis B | pro/medium | 4/7 |

B-blind pro/medium gagal 5/7 padahal prompt-nya kecil (~3k chars), sementara
A pro/medium yang jauh lebih besar berhasil 5/7 — ukuran prompt saja tidak
menjelaskan kegagalan ini. Polanya konsisten dengan stall backend Gemini web
pada jalur pro, dan perlu dicek kenapa tier fallback tidak menyelamatkan
sub-langkah B di jalur benchmark ini.

## Caveat metodologi

Dua fase benchmark ini tidak homogen, jadi wins tidak boleh digabung begitu
saja: t01–t03 memakai thinking/high untuk A/B dan pro/medium untuk C,
sedangkan t04–t10 memakai pro/medium untuk A/B dan fast/low untuk C, setelah
perbaikan bench (streaming, sesi segar per panggilan, evidence dipangkas,
timeout 150s). Perbandingan yang sah hanya di dalam tiap fase.

## Langkah berikutnya yang disarankan

1. Perbaiki reliabilitas sub-langkah B dulu (retry/fallback yang benar-benar
   bekerja di jalur bench, terutama B-blind pro), ukur ok-rate-nya terpisah.
2. Ulangi benchmark homogen: A, B, C di tier yang sama, dan tetapkan di muka
   bahwa vonis hanya dihitung dari tugas 3-arm lengkap.
3. Sampai B mengalahkan A **dan** C pada tugas lengkap dengan biaya token
   yang masuk akal, Quality Mode tetap opt-in via `FROSTBYTE_QUALITY_MODE=1`
   untuk tugas penting, bukan default.
