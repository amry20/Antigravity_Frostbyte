# Benchmark native v3 - pemicu disagreement tajam + adversary teruji (ronde 12)

Tanggal: 2026-12-20. Backend native (gemini-3-flash, semua arm+judge model
sama), budget evidence 5.000 karakter, tugas/judge/rubrik/arm A/C sama persis
seperti v1/v2. Output `reports/bench_native_v3.jsonl`.

## Masalah yang diperbaiki

Pemicu ronde 11 membandingkan overlap file blind vs plan. Karena plan ditulis
SETELAH melihat blind, file hampir selalu tumpang tindih dan pemicu tidak
pernah menyala (challenge dilewati 10/10 di v2) - adversary tidak pernah
teruji di konfigurasi ramping.

## Pemicu baru (deterministik, non-LLM)

`debate_engine.blind_plan_disagreement(blind, plan)` membandingkan substansi,
mengembalikan {triggered, reasons, signals} dan tercatat di artefak:

1. `plan_no_line_citations` - plan tidak mengutip satu pun file:line.
2. `root_cause_divergence` - overlap token ROOT CAUSE plan vs blind < 0,55.
3. `blind_hypothesis_ignored` - ada hipotesis bernomor blind yang jejak
   tokennya di plan < 0,30 (diam-diam dibuang plan).
4. `scope_expansion` - plan menyebut >=3 file (basename) yang tidak disebut
   blind.
5. Blind/plan kosong selalu memicu.

Challenge ramping ronde 11 dipakai saat menyala; sintesis menerima hasilnya.
Di produksi, challenge tetap wajib (gate tidak dilemahkan); pemicu disurface
ke hint fase CHALLENGE agar adversary menyerang celah blind-vs-plan yang
nyata, bukan checklist generik.

## Kalibrasi offline (artefak tersimpan, sebelum v3 dijalankan)

- Native v1: menyala 6/10, termasuk ketiga kekalahan B (t05 divergensi
  root-cause, t07 tanpa sitasi baris + hipotesis diabaikan, t08 hipotesis
  diabaikan).
- Native v2: menyala 4/10, termasuk judge-disagreement t02/t08; diam pada
  kemenangan konvergen t04/t06/t10.
- Bukan 0/10, bukan 10/10, dan menyala pada tugas yang memang bermasalah.

## Hasil v3 per tugas

| Tugas | Pemicu | Alasan | A | C | B | Chars B | Winner |
|---|---|---|---|---|---|---|---|
| t01 | tidak | - | 19/15 | 19/16 | 24/22 | 9.218 | B |
| t02 | tidak | - | 21/22 | 23/17 | 14/17 | 9.696 | disagreement |
| t03 | YA | no_line_citations, root_cause_divergence | 19/13 | 21/15 | 12/24 | 12.166 | disagreement |
| t04 | tidak | - | 11/22 | 10/14 | 21/17 | 9.882 | disagreement |
| t05 | tidak | - | 16/19 | 13/17 | 24/24 | 9.903 | B |
| t06 | tidak | - | 18/23 | 20/24 | 18/19 | 10.153 | C |
| t07 | YA | no_line_citations | 20/23 | 9/18 | 13/5 | 11.826 | A |
| t08 | YA | no_line_citations | 19/19 | 19/15 | 23/20 | 12.383 | B |
| t09 | tidak | - | 23/20 | 16/12 | 18/23 | 9.921 | disagreement |
| t10 | tidak | - | 20/19 | 20/19 | 24/24 | 10.172 | B |

Pemicu menyala 3/10 (t03/t07/t08) - adversary benar-benar berjalan dan
tercatat, bukan dilewati diam-diam.

## Agregat v1 vs v2 vs v3

| Metrik | v1 | v2 | v3 |
|---|---|---|---|
| Valid | 10/10 | 10/10 | 10/10 |
| Wins | B4 A3 C0 disag3 | B6 A0 C0 disag4 | B4 A1 C1 disag4 |
| Rata-rata B / A / C | 18,75 / 18,55 / 16,30 | 20,95 / 17,05 / 16,80 | 19,30 / 19,05 / 16,85 |
| Selisih B-A | +0,20 | +3,90 | +0,25 |
| Prompt chars B/tugas | 14.022 | 9.945 | 10.532 |
| Rasio biaya B/A | 2,68x | 1,90x | 2,01x |

## Apakah adversary membantu?

Bukti per tugas yang menyala, apa adanya:

- t08: B menang 23/20 - adversary tidak menyakiti, mungkin membantu
  (v2 tanpa adversary tugas ini disagreement, B rata-rata 16,0).
- t03: disagreement ekstrem 12/24 - satu judge menilai sintesis terbaik,
  satu menilai terburuk; adversary tidak menghasilkan keputusan yang stabil.
- t07: B kalah telak 13/5 - plan sendiri berhalusinasi file yang salah
  (warisan blind), challenge tidak menangkapnya, sintesis mengarang sitasi
  `@L`. Adversary tidak menyebabkan kegagalan, tapi juga tidak menyelamatkan.

Kesimpulan jujur: adversary dengan pemicu ini NETRAL cenderung belum
terbukti membantu. Ia teruji sekarang (3/10, tercatat), biayanya kecil
(+~590 chars/tugas rata-rata vs v2), tetapi tidak ada bukti ia mengangkat
skor; kegagalan terbesar (t07) adalah anchoring blind->plan yang tidak
ditangkap challenge ramping.

Noise antar-run besar dan harus diakui: rata-rata A naik 17,05 -> 19,05
tanpa perubahan arm A, B turun 20,95 -> 19,30. Selisih B-A v2 (+3,90)
sebagian noise; v3 (+0,25) juga. Satu run 10 tugas tidak bisa memisahkan
efek adversary dari varians model/judge.

## Vonis aturan terkunci

Pada run v3 saja: mayoritas TIDAK terpenuhi (B 4/10), selisih berarti TIDAK
terpenuhi (+0,25), biaya 2,01x. Ini lebih lemah dari v2. Digabung tiga run
native, B adalah arm terkuat secara konsisten melawan C dan tidak pernah
kalah agregat dari A, tetapi keunggulan atas A tidak stabil antar-run.

## Rekomendasi

Pertahankan adversary DENGAN pemicu ini, bukan selalu dan bukan dihapus:
biayanya sekarang kecil dan terukur, ia hanya berjalan pada sinyal risiko
nyata, dan menghapusnya berdasarkan satu run noisy sama tidak berdasarnya
dengan mengklaim ia membantu. Yang lebih menjanjikan daripada menambah
challenge adalah menyerang anchoring blind->plan (t07): plan wajib
memverifikasi file blind terhadap evidence sebelum mengadopsinya. Itu
iterasi berikutnya bila Bokir menyetujui; tidak dilakukan diam-diam di sini.

Suite penuh: 1.131 passed. Sisa belum terbukti: efek adversary terpisah
dari noise (perlu run berulang / tugas lebih banyak), semua arm+judge model
flash sama, tugas backlog tanpa ground truth tersegel.
