# Benchmark ronde 14 - eskalasi sintesis/challenger via bridge Gemini web (v7)

Tanggal: 2026-12-20. Tugas/judge/rubrik/arm A/C/budget 5.000 sama seperti
v5/v6. Blind/plan tetap native gemini-3-flash; B-challenge (saat pemicu
menyala) dan B-sintesis lewat bridge lokal gemini-web-bridge-cli
(127.0.0.1:18765, model gemini-4-neon-medium, x_new_chat per panggilan,
fallback native tercatat). Judge tetap flash native.

## Spike
- GET /v1/models 200; chat completion kecil 200 dalam 7,4 dtk.
- gemini-4-neon-medium menjawab 9,2 dtk; gemini-2.5-pro 6,2 dtk.
- Sesi web bersama terbukti mengontaminasi (konteks 45->47 turns, jawaban
  melanjutkan percakapan pengguna); x_new_chat sempat 409 composer_dirty
  (draft belum terkirim), lalu berhasil memberi chat segar tanpa footer.

## Hasil v7 vs agregat v5+v6
| Run | Valid | Wins B/A/C/disag | Rata-rata B/A/C | B-A | Biaya B/A |
|---|---|---|---|---|---|
| v5+v6 agregat | 20/20 | 8/1/3/8 | 18,88/18,18/19,08 | +0,70 | 2,17x |
| v7 bridge | 10/10 | 0/5/3/2 | 9,70/22,05/21,30 | -12,35 | 2,13x |

- Bridge: 15 panggilan, semua transport bridge, fallback 0, latency
  min/median/maks 3,3/10,3/36,7 dtk. Total run 478 dtk.
- B kalah telak di 8/10 tugas (skor B 5-8 di t01-t04, t06-t08).

## Diagnosis kegagalan (dari output tersimpan)
Model web yang lebih kuat tidak otomatis patuh kontrak sintesis:
1. Kontaminasi sesi tetap lolos di sebagian panggilan meski x_new_chat:
   t03 dan t07 sintesis menjawab percakapan pengguna soal ekstensi/
   screenshot, bukan tugas benchmark.
2. Format kontrak diabaikan: t01/t08 mengeluarkan citation-check/objections
   ala challenge, bukan ROOT CAUSE/EVIDENCE/DECISION/RISKS/VERIFY;
   t06 mengeluarkan JSON tool-call run_command.
3. Hanya t09/t10 sintesis berbentuk kontrak dan kompetitif (21 dan 19).

## Vonis kriteria "sempurna"
Mayoritas GAGAL (0/10), selisih +2 GAGAL (-12,35), biaya <=2x GAGAL (2,13x),
tanpa kalah telak GAGAL (8/10), valid 10/10 TERCAPAI, sitasi final bersih
oleh gate deterministik. Suite 1.137 passed.

## Rekomendasi
Eskalasi bridge TIDAK layak jadi default sintesis/challenger dalam bentuk
ini. Transport-nya andal dan cepat, tetapi kepatuhan kontrak dan isolasi
sesi tidak terjamin. Provider dipertahankan sebagai opt-in eksplisit
(FROSTBYTE_SYNTH_BACKEND=bridge, default native) dengan fallback native.
Sebelum dicoba lagi perlu: isolasi sesi yang terbukti per panggilan,
penegakan format output (validasi kontrak + retry/fallback bila melanggar),
dan mode chat bukan task/tool. Satu run v7; noise tidak menjelaskan
selisih sebesar ini.
