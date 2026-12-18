# Round 2 Notes — Leakage & Brief Quality

## Apa yang berubah
1. **D1 (`src/frostbyte/hook.py`: `_plan_gate_instruction`)**:
   - Sebelumnya `gate_shown_{sid}.hash` hanya meng-hash `packet_txt` dan tetap mengirim ~1.950 char boilerplate statis `STEP 1`/`STEP 2` di setiap panggilan berulang.
   - Sekarang `state_hash` dihitung dari keseluruhan `full_msg` ter-render (mencakup status vote `hv`/`rv`/`ev`, `round`, `plan_hash`, `object_note`, `cc_arg`, `open_ids`, dan `packet_txt`).
   - Panggilan pertama atau saat state berubah tetap mengirim `full_msg` penuh (`STEP 1`/`STEP 2`); panggilan berulang saat state identik mengirim pengingat ringkas (~194 char) yang tetap memuat status aktif + `"unchanged since the last"` + perintah `plan-vote`.
   - Total 5 panggilan berulang turun dari `11228` -> `3000` char (`-73.28%`).
2. **D2 (`src/frostbyte/collab_blackboard.py`: `format_execution_brief`)**:
   - Sebelumnya `- Plan:` dipotong keras di `note[:420]` sebelum menghitung sisa budget `max_chars=1600`, dan baris `- Why:` yang duplikat tetap dimasukkan.
   - Sekarang seluruh section prioritas (`Goal`, `Contract`, `Plan of record`, `steps`/`files`, `Verify`, `Accepted risks`, `OPEN objections`, `Votes`, `Helper memo`, `Challenge focus`) diukur lebih dulu, lalu sisa budget `max_chars` dialokasikan ke `- Plan:` dan setelahnya ke `- Why:` non-duplikat.
   - Untuk fixture plan 1.400 char, `1339` char masuk ke brief (vs `420` baseline, `+218.81%`) dengan total brief `1600 <= 1600` dan `Verify:` tetap utuh.
3. **Tests (`tests/test_round2_leakage.py`)**:
   - Mengunci reduksi `>= 70%` pada 5 panggilan D1, invalidasi cache saat `helper_plan_vote` atau `plan_objection_note` berubah, serta retensi plan `>= 900` char + penghapusan `Why:` duplikat pada D2.

## Apa yang TIDAK berubah
- `delta_turn_chars` / full-tail turn di pipeline MITM (`tail_condenser.py` / `mitm_pipeline.py`) dan `context_slices` tidak disentuh di ronde ini.
- Jalur bukti eksekusi (`kind=test` / `runtime_log`), gate consensus, dan kontrak `format_debate_packet` tetap utuh.
- `.venv`, `CatGPT-Gateway-main`, dan board sesi lain tidak disentuh.

## Risiko
- Jika pemanggil eksternal mem-parse `STEP 1` atau `STEP 2` dari panggilan ke-2 dst. pada state yang persis sama, teks penuh tidak muncul ulang kecuali state/vote/objection berubah atau `gate_shown_{sid}.hash` dihapus (perilaku panggilan ke-1 tetap identik).
- Pada `max_chars` sangat kecil (mis. `< 600`), slot `- Plan:` bisa menyusut agar `Verify:` dan `Votes:` tidak terpotong.
