# API synthesis escalation v10 — implementasi siap, benchmark menunggu key

Tanggal: 2026-12-20. Arah baru Bokir: API OpenAI-compatible
`https://api.bariska.cloud/v1` untuk sintesis/challenger, menggantikan arah
perbaikan bridge-409.

## Status spike

- `GET /v1/models` tanpa key: HTTP 401 `invalid_api_key` (endpoint hidup,
  auth wajib). Daftar model dan chat completion belum bisa diverifikasi
  karena API key tidak tersedia di konteks agen yang menjalankan tugas ini;
  key tidak boleh ditulis ke file/repo/log.
- Benchmark v10-api BELUM dijalankan. Menunggu key disediakan sebagai
  environment variable proses benchmark saja:
  `FROSTBYTE_SYNTH_API_KEY`, plus `FROSTBYTE_SYNTH_API_MODEL` (model
  terkuat dari /v1/models) dan opsional `FROSTBYTE_SYNTH_API_BASE`.

## Implementasi (siap pakai)

- `debate_providers.api_chat`: POST `/chat/completions`, key hanya header
  Authorization dari env, tidak pernah dicetak/di-commit/dikembalikan di meta.
  Validasi kontrak output (seksi ROOT CAUSE/EVIDENCE/DECISION/RISKS/VERIFY
  untuk sintesis; non-JSON untuk challenge) dengan satu retry pengingat
  format, lalu fallback native tercatat. Usage token API dicatat di meta
  bila dikembalikan server.
- `ApiDebateProvider`: opt-in `FROSTBYTE_SYNTH_BACKEND=api`, default tetap
  native flash; blind/plan tetap native.
- Benchmark: `--synth-backend api`, arm A/C/judge/rubrik/budget sama;
  artefak mencatat transport/model/latency/attempts/usage/fallback.
- Test offline mock: sukses+usage, retry kontrak, HTTP error, env kosong,
  key tidak bocor ke meta. Suite penuh 1.145 passed.

## Diagnosis bridge-409 (pekerjaan sebelumnya, dihentikan sesuai arahan baru)

`composer_dirty` berasal dari preflight guarded turn di ekstensi bridge:
`x_new_chat` saja mengaktifkan guarded mode, dan draft tak terkirim di
composer membuat turn ditolak 409. Kandidat perbaikan sisi FrostByte:
kirim `x_guarded_mcp:false` bersama `x_new_chat:true` (new chat tetap
dihormati, preflight draft dilewati) + retry/backoff. Belum diterapkan/
dibuktikan karena arah diganti ke API.

## Berikutnya

Sediakan key via env proses, spike /v1/models, pilih model terkuat,
jalankan `bench_quality_live.py --synth-backend api --limit 10
--budget-chars 5000 --out reports/bench_api_v10.jsonl`, lalu vonis
kriteria sempurna dari artefaknya. Key yang pernah tertulis di chat
sebaiknya dirotasi setelah pengujian.
