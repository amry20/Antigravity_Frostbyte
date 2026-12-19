# Benchmark native ronde 13 - kejar "sempurna" (v4/v5/v6)

Tanggal: 2026-12-20. Backend native gemini-3-flash, budget 5.000, tugas/
judge/rubrik/arm A/C sama seperti v1-v3. Batas 2 iterasi perbaikan dipatuhi;
v6 adalah run konfirmasi konfigurasi iterasi 2.

## Perubahan
1. Gate sitasi deterministik (`debate_engine.verify_citations/repair_citations`):
   sitasi file:line plan & sintesis dicek terhadap evidence header + file/baris
   nyata repo; sitasi palsu diperbaiki non-LLM (nomor baris dibuang). Tercatat
   di artefak `citation_gate`. Di v6 t06 gate menangkap & memperbaiki 11 sitasi
   palsu plan; sintesis final di semua run tidak menyisakan sitasi invalid.
2. Anti-anchoring plan: blind = hipotesis belum terverifikasi, plan membentuk
   root cause sendiri dari evidence, file di luar evidence ditolak.
3. Challenge fact-check sitasi terhadap daftar anchor sah.
4. Iterasi 2 (setelah v4): sintesis = editor minimal-edit atas plan, daftar
   anchor dicabut dari prompt sintesis (v4 menunjukkan sintesis bebas memilih
   file anchor tak relevan dan menghancurkan plan bagus: t01/t09/t10).

## Hasil per run
| Run | Valid | Wins B/A/C/disag | Rata-rata B/A/C | B-A | Biaya B/A | Kalah telak B (<= -5) |
|---|---|---|---|---|---|---|
| v4 iter1 | 10/10 | 1/2/3/4 | 14,15/19,85/18,80 | -5,70 | 2,19x | t01,t05,t06,t07,t09,t10 |
| v5 iter2 | 10/10 | 3/0/2/5 | 18,75/17,40/18,90 | +1,35 | 2,13x | t01,t08 |
| v6 konfirmasi | 10/10 | 5/1/1/3 | 19,00/18,95/19,25 | +0,05 | 2,22x | t01,t07,t09 |
| Agregat v5+v6 | 20/20 | 8/1/3/8 | 18,88/18,18/19,08 | +0,70 | 2,17x | 5 dari 20 |

## Vonis kriteria "sempurna"
1. Tanpa kalah telak: GAGAL (t01 berulang -10,5/-12,5; t07/t08/t09 sesekali).
2. Mayoritas + B-A >= +2: GAGAL (agregat B 8/20, +0,70; C agregat di atas B).
3. Biaya <= 2,0x: GAGAL (2,13-2,22x; challenge menyala lebih sering).
4. Valid 10/10: TERCAPAI semua run.
5. Sitasi tidak mengarang: TERCAPAI di output final (gate deterministik).
6. Suite: 1.132 passed + 1 gagal latency flaky yang lolos saat diulang
   sendiri (test_mitm_summarizer determinism/latency); test baru gate lolos.

Kesimpulan jujur: TIDAK sempurna. Gate sitasi adalah perbaikan nyata dan
permanen. Tetapi mutu B tetap varians tinggi: tugas yang sama (t01) kalah
telak berulang, sementara tugas lain menang besar; noise antar-run dan
judge disagreement (8/20) membuat keunggulan atas A tidak stabil, dan C
menyamai/melewati B di agregat iterasi ini. Iterasi dihentikan sesuai batas;
mengejar kriteria dengan tuning prompt lagi akan mengejar noise. Langkah
berikutnya yang masuk akal bukan prompt: ground truth tersegel + tugas lebih
banyak, atau model challenger/sintesis lebih kuat dari flash.
