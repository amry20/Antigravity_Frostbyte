# Benchmark native 10 tugas — vonis

Tanggal: 2026-12-20. Backend native (gemini-3-flash, semua arm+judge model sama), budget evidence default harness 5.000 karakter, output `reports/bench_native_v1.jsonl`.

| Tugas | A (j0/j1) | C (j0/j1) | B (j0/j1) | Chars A | Chars C total | Chars B | Winner | Detik |
|---|---|---|---|---|---|---|---|---|
| t01 | 17/22 | 18/16 | 17/16 | 4747 | 10417 | 13542 | disagreement | 43.7 |
| t02 | 17/15 | 9/9 | 23/24 | 5188 | 10613 | 13355 | B | 41.7 |
| t03 | 17/15 | 16/15 | 25/23 | 5399 | 10697 | 13948 | B | 37.1 |
| t04 | 11/16 | 12/19 | 24/12 | 5230 | 10449 | 13968 | disagreement | 41.6 |
| t05 | 24/24 | 23/23 | 15/14 | 5395 | 11046 | 14538 | A | 45.6 |
| t06 | 19/15 | 19/15 | 24/25 | 5289 | 10831 | 13816 | B | 36.0 |
| t07 | 22/22 | 19/20 | 10/9 | 5288 | 10679 | 13680 | A | 39.8 |
| t08 | 21/22 | 20/21 | 14/14 | 5354 | 10766 | 14710 | A | 38.0 |
| t09 | 23/15 | 9/8 | 16/23 | 5294 | 10611 | 13943 | disagreement | 43.1 |
| t10 | 18/16 | 18/17 | 24/23 | 5176 | 10564 | 14728 | B | 34.8 |

## Ringkasan

- Valid: 10/10 (valid_rate 1.0). Wins: B 4, A 3, C 0, disagreement 3.
- Arm A: rata-rata skor 18.55/25 (n=20 penilaian), rata-rata prompt chars 5,236, total 52,360.
- Arm B: rata-rata skor 18.75/25 (n=20 penilaian), rata-rata prompt chars 14,023, total 140,228.
- Arm C: rata-rata skor 16.30/25 (n=20 penilaian), rata-rata prompt chars 10,667, total 106,673.
- Rasio biaya prompt chars: B/A 2.68x, C/A 2.04x, B/C 1.31x. (C total = panggilan A yang dipakai ulang + verifier.)
- Total waktu tercatat: 401.4 detik untuk 10 tugas.

## Vonis terhadap aturan terkunci

Aturan ronde 9: B harus mengalahkan A dan C pada mayoritas tugas valid dengan selisih berarti dan biaya sebanding agar QM layak default; C setara B berarti evidence+verifier saja cukup; A menang berarti QM tidak membayar.

Hasil: B menang 4/10, A 3/10, disagreement 3/10, C 0/10. B adalah arm terkuat secara wins dan rata-rata skor, dan C jelas di bawah B sehingga ablation verifier-saja tidak setara. Tetapi B tidak mencapai mayoritas (>5/10) dan selisih rata-rata skor atas A kecil, sementara biaya prompt B sekitar 2-3x A. Dengan aturan terkunci secara ketat, syarat "mayoritas + selisih berarti + biaya sebanding" TIDAK terpenuhi penuh.

## Implikasi untuk QM default

Quality Mode sudah dijadikan default atas keputusan Bokir. Data ini mendukung QM sebagai peningkat mutu yang nyata tapi marginal pada model flash yang sama, bukan keunggulan telak. Rekomendasi jujur: pertahankan QM default untuk tugas penalaran penting, tetapi pangkas biaya B (blind/challenge lebih ramping, debat hanya saat disagreement) agar rasio biaya turun; untuk tugas sepele jalur fast tetap. Jangan klaim QM terbukti membayar penuh di semua tugas.

## Keterbatasan

- Semua arm dan judge memakai model native yang sama (gemini-3-flash): ini menguji metode, bukan keunggulan model; judge sekeluarga dengan peserta.
- Tugas dari backlog FrostByte tanpa ground truth tersegel; skor adalah penilaian judge, bukan kebenaran terverifikasi eksekusi.
- Satu run, 10 tugas, dua judge; disagreement 3/10 menunjukkan noise penilaian berarti.
- Prompt chars adalah proksi biaya, bukan token terukur atau biaya uang.
