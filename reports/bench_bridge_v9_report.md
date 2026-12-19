# Benchmark bridge synthesis v9 — rerun bersih setelah kontaminasi v7

Tanggal: 2026-12-20. Konfigurasi sama persis v7: 10 tugas, arm A/C/judge/rubrik/budget sama,
sintesis+challenger bridge (`--synth-backend bridge`), blind/plan native flash.
Run v8 dibatalkan/dihentikan paksa atas permintaan Bokir di tengah jalan (3 tugas tercatat di log,
artefak parsial `bench_bridge_v8.*` tidak dicampur ke hasil ini).

## Hasil v9

- Valid 10/10. Wins: **B 4, A 0, C 3, disagreement 3**.
- Rata-rata skor: **B 18,55 vs A 18,20 vs C 17,85**; selisih B-A **+0,35**.
- Biaya prompt chars B rata-rata 11.420/tugas, rasio **2,18x A** (5.236).
- Total 391 detik. Sitasi final bersih di semua tugas (citation gate ok).
- Per tugas B: t01 disagreement (22/14), t02 C (14/17), t03 disagreement (9/14),
  t04 B (24/15), t05 C (15/16), t06 C (16/21), t07 B (25/21), t08 B (24/25),
  t09 disagreement (13/18), t10 B (24/24). Tidak ada kekalahan telak B.

## Kontaminasi: tidak ditemukan, tapi bridge-nya yang gagal

- Tidak ada output B yang melanjutkan percakapan pengguna, tidak ada pelanggaran format
  ROOT CAUSE, tidak ada JSON tool-call. Kegagalan mutu v7 (B 9,70, wins 0) tidak terulang.
- Namun dari 17 percobaan panggilan bridge, hanya **3 berhasil** (t01 challenge+sintesis,
  t02 challenge; latency 7,5-17,2 detik). **14 gagal `bridge_http_409` (composer_dirty)**
  dan jatuh ke fallback native flash, tercatat `fallback: true` di artefak.
- Artinya skor v9 sebagian besar adalah skor sintesis native flash hasil fallback, bukan
  bukti mutu sintesis bridge. Pemulihan dari v7 membuktikan kontaminasi pemakaian bersamaan
  adalah penyebab utama keruntuhan v7, sekaligus membuktikan bridge tidak andal untuk
  panggilan chat-segar beruntun.

## Perbandingan

| Run | Wins B/A/C/disag | B | A | C | B-A | Biaya B/A |
|---|---|---|---|---|---|---|
| v7 bridge (kontaminasi) | 0/5/3/2 | 9,70 | 22,05 | 21,30 | -12,35 | 2,13x |
| v9 bridge (bersih, mayoritas fallback) | 4/0/3/3 | 18,55 | 18,20 | 17,85 | +0,35 | 2,18x |
| Agregat native v5+v6 | 8/1/3/8 dari 20 | 18,88 | 18,18 | 19,08 | +0,70 | 2,17x |

## Vonis

Kriteria sempurna tidak terpenuhi (mayoritas gagal 4/10, selisih +0,35 < +2,0, biaya
2,18x > 2,0x; valid 10/10, tanpa kalah telak, sitasi bersih tercapai).
Bridge **tidak layak jadi default** sintesis/challenger: bahkan tanpa pemakaian bersamaan,
409 composer_dirty membuat 14/17 panggilan gagal. Tetap opt-in eksplisit dengan syarat
operasional: jangan memakai Gemini web bersamaan, dan terima fallback native sebagai jalur
sebenarnya. Sebelum dicoba lagi perlu perbaikan 409 (retry/backoff atau sesi persisten
per tugas) dan run di mana mayoritas sintesis benar-benar dari bridge.
