# Round 9 — Benchmark yang bisa dipercaya + accept anti-cache

## Yang dikerjakan

### Harness benchmark v2 (`scripts/bench_quality_live.py`, ditulis ulang)

Diagnosis ronde 8 yang diperbaiki:
1. Arm QM kini berakhir dengan **sintesis final**; hanya sintesis yang
   dinilai, bukan rencana+tantangan yang ditempel melawan jawaban bersih.
2. Ketiga arm menerima **evidence pack yang sama** (repo map goal-aware +
   slice kata kunci deterministik, cap `--budget-chars`, default 16k) dan
   kontrak output yang sama (ROOT CAUSE/EVIDENCE/DECISION/RISKS/VERIFY,
   <=350 kata).
3. Tiga arm: A single thinking/high, C single+verifier-revision
   (ablation tanpa collab), B QM blind->plan->challenge->synthesis.
4. **Dua judge fast/low** independen, urutan output dirotasi/dibalik
   antar judge, rubrik keputusan (root_cause/evidence/decision/risk/
   verify), JSON ketat. Judge gagal = `invalid`, bukan tie; disagreement
   antar judge dicatat apa adanya.
5. **Output penuh semua arm disimpan** di record; `--judge-only`
   menilai ulang tanpa mengulang panggilan mahal.
6. Checkpoint per panggilan (`<out>.state.json`): resume tidak membayar
   ulang panggilan yang sudah berhasil.
7. Preflight `relay_ready_for_dispatch()` sebelum mulai; relay tidak
   sehat = berhenti sebelum membakar quota (exit 3).
8. `--tasks file.json` menerima tugas anti-kontaminasi dengan
   `ground_truth` tersegel yang hanya dilihat judge.
9. Summary mencetak valid_rate dan wins; valid_rate < 0,8 = exit 3
   "measurement failed", bukan vonis untuk arm mana pun.

### `frostbyte accept` anti-cache + guard destruktif

- Ditemukan: perintah test accept berjalan lewat `run_wrapped_command`
  yang membaca CommandCache — exit 0 bisa berasal dari cache tanpa test
  benar-benar berjalan. Sekarang accept memakai `fresh=True` (skip cache
  read); exit code cache bukan bukti.
- `runner.destructive_command_reason()` menolak perintah destruktif
  (rm -rf, Remove-Item -Recurse, del /s, format, git reset --hard,
  git clean -f, shutdown, dll) sebelum eksekusi di jalur CLI accept,
  menutup celah "guard hook hanya berlaku lewat hook" dari ronde 8.

## Verifikasi

- `tests/test_bench_quality_live.py` baru: 8 test offline (parse judge
  ketat, invalid != tie, rotasi dua judge, checkpoint, evidence cap,
  guard destruktif, flag fresh).
- Targeted: bench + quality_mode + quality_round6 = 24 passed.
- Evidence builder diuji live read-only: 9.732 char untuk t02.
- Preflight diuji live: relay sedang tidak ready (`relay_ready False`),
  jadi benchmark live TIDAK dijalankan ronde ini — sesuai desain,
  harness menolak membakar quota saat sidecar tidak sehat.

## Belum / langkah berikut

1. Jalankan benchmark v2 saat relay sehat:
   `python scripts/bench_quality_live.py --out reports/bench_v2.jsonl`
   (atau `--tasks` dengan daftar anti-kontaminasi + ground truth).
2. Aturan keputusan dikunci sebelum hasil terlihat: B harus mengalahkan
   A dan C pada mayoritas tugas valid; bila C ~= B, pertahankan evidence
   + verifier untuk model tunggal; bila A menang lagi, QM tetap opt-in.
3. Arm B masih proxy relay untuk peran executor (Main IDE tidak bisa
   dikemudikan harness); yang berubah: evidence, sintesis, dan judging
   kini adil. Klaim produk penuh tetap butuh sesi QM nyata.
