# Benchmark native v2 — pemangkasan biaya & varians arm B (ronde 11)

Tanggal: 2026-12-20. Backend native (gemini-3-flash, semua arm+judge model sama),
budget evidence 5.000 karakter, tugas/judge/rubrik sama seperti v1.
Output `reports/bench_native_v2.jsonl`.

## Perbaikan yang diuji (satu iterasi, disetujui Bokir)

1. Blind ramping: repo map dibatasi 1.200 karakter di prompt blind, output
   <=150 kata/3 hipotesis, larangan mengarang file:line. Produksi:
   `_build_blind_prompt` repo map dibatasi 4.000 karakter, analisis <=150 kata.
2. Challenge ramping: plan dibatasi 1.800 karakter, output <=100 kata/2
   keberatan, wajib menghormati batasan eksplisit goal.
3. Kontrak sintesis: setiap klaim root cause/decision wajib sitasi file:line
   yang disalin verbatim dari plan/evidence; dilarang mengarang nomor baris
   (plan tanpa baris -> sitasi path saja); evidence kunci plan tidak boleh
   dibuang kecuali dibantah review; batasan goal dihormati.
   Alasan dari artefak v1: pada t05/t07/t08 plan sering tanpa file:line lalu
   sintesis mengarang nomor baris, dan menelan tambahan challenge yang
   melanggar goal (mis. mempertahankan heartbeat pada t08).
4. Challenge penuh hanya saat disagreement nyata: pemicu deterministik
   `blind_plan_disagreement` (overlap file blind vs plan < 0,5, atau salah
   satu kosong). Bila konvergen, challenge diganti catatan tercatat
   (`B-challenge-skipped`, 0 chars) dan sintesis tetap jalan.

## Hasil per tugas

| Tugas | v1 winner | v2 A (j0/j1) | v2 C | v2 B | Chars A | Chars B | v2 winner |
|---|---|---|---|---|---|---|---|
| t01 | disagreement | 23/23 | 23/23 | 16/17 | 4747 | 9424 | disagreement |
| t02 | B | 18/15 | 18/17 | 17/18 | 5188 | 9487 | disagreement |
| t03 | B | 17/14 | 12/13 | 23/22 | 5399 | 9982 | B |
| t04 | disagreement | 20/19 | 14/13 | 22/25 | 5230 | 9657 | B |
| t05 | A | 17/17 | 17/17 | 24/21 | 5395 | 10282 | B |
| t06 | B | 5/5 | 15/14 | 24/24 | 5289 | 10455 | B |
| t07 | A | 18/13 | 9/13 | 16/24 | 5288 | 9629 | disagreement |
| t08 | A | 19/24 | 19/22 | 14/18 | 5354 | 10046 | disagreement |
| t09 | disagreement | 19/16 | 20/22 | 22/24 | 5294 | 10075 | B |
| t10 | B | 20/19 | 16/19 | 24/24 | 5176 | 10420 | B |

## Agregat v1 vs v2

| Metrik | v1 | v2 |
|---|---|---|
| Valid | 10/10 | 10/10 |
| Wins | B4 A3 C0 disagreement3 | B6 A0 C0 disagreement4 |
| Rata-rata skor B / A / C | 18,75 / 18,55 / 16,30 | 20,95 / 17,05 / 16,80 |
| Selisih rata-rata B-A | +0,20 | +3,90 |
| Prompt chars B rata-rata | 14.022 | 9.945 |
| Rasio biaya B/A | 2,68x | 1,90x |
| Langkah B rata-rata | blind 2.903, plan 6.812, challenge 1.486, sintesis 2.820 | blind 1.528, plan 6.235, challenge 0 (dilewati 10/10), sintesis 2.181 |
| Total waktu | 401,4 dtk | 323,4 dtk |

## Vonis aturan terkunci

Mayoritas: terpenuhi (B 6/10, A dan C 0). Selisih berarti: terpenuhi pada
run ini (+3,90 poin rata-rata). Biaya sebanding: membaik berarti (2,68x ->
1,90x) dan kini di bawah C (2,03x), tetapi tetap hampir dua kali A.
Secara keseluruhan aturan terkunci kini terpenuhi jauh lebih kuat daripada v1,
dengan catatan kejujuran di bawah.

## Catatan kejujuran / sisa varians

- Pemicu disagreement tidak pernah menyala: challenge dilewati 10/10 karena
  plan melihat blind sehingga file yang disebut hampir selalu tumpang tindih.
  Jadi v2 menguji B = blind + plan + sintesis tanpa adversary, bukan debat
  penuh selektif. Pemicu perlu sinyal yang lebih tajam (mis. bandingkan root
  cause, bukan file) bila adversary ingin dipertahankan untuk kasus langka.
- Rata-rata A turun (18,55 -> 17,05) termasuk anomali t06 A 5/5; sebagian
  selisih B-A adalah noise run-ke-run, bukan murni perbaikan B. Skor B sendiri
  naik 18,75 -> 20,95 dan kekalahan telak v1 (t05/t07/t08) tidak terulang
  sebagai kekalahan: t05 jadi kemenangan B, t07/t08 disagreement.
- Disagreement judge naik 3 -> 4; noise penilaian tetap berarti.
- Semua arm+judge model flash sama, tugas backlog tanpa ground truth tersegel,
  satu run per versi. Ini bukti pemangkasan berhasil dan QM membayar pada
  pengukuran ini, bukan klaim mutu final.
