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

## Hasil spike terautentikasi + benchmark v10 (2026-12-20)

Key disediakan Bokir eksplisit di chat dan dipakai hanya sebagai env var
proses benchmark; tidak ditulis ke file/repo/log/laporan ini. Rotasi key
disarankan setelah pengujian karena pernah tertulis di chat.

- `GET /v1/models`: HTTP 200. Model tersedia: `auto`,
  `deepseek-v4.1-flash`, `model-nakal`, `gpt-6-luna`, `gpt-6.1-sol`,
  `glm-5.3-flash`, `deepseek-v4-1-flash-uncensored`,
  `deepseek-v4.1-flash-1214`, `gpt-6-astra`, `kimi-k3.1-pro`.
- Probe chat kecil: `gpt-6.1-sol` menjawab ~2,9 dtk, `gpt-6-astra`
  ~1,9 dtk, `kimi-k3.1-pro` HTTP 502. Dipilih `gpt-6.1-sol` sebagai
  kandidat terkuat yang menjawab stabil pada probe.
- Benchmark: 10 tugas, budget 5.000, arm A/C/judge/rubrik sama seperti
  v5/v6, sintesis+challenger API, blind/plan native flash. Valid 10/10,
  total prompt chars 213.575, durasi tercatat ~403 dtk.
- Wins: B2/A2/C2/disagreement4. Rata-rata skor B 15,70 vs A 20,75 vs
  C 20,60; B-A = -5,05. Per tugas B hanya unggul jelas t02/t10
  (23/23), kalah telak t01/t03/t05/t07 (9,5-13,5 melawan A 21,5-24,5).
- Biaya prompt B 10.648 chars/tugas = 2,03x A (5.236).
- Panggilan API: 14 percobaan (10 sintesis + 4 challenge terpicu),
  10 berhasil dijawab API (71%), 4 sintesis jatuh ke fallback native
  flash (t02/t04/t07/t08; alasan fallback tidak tercatat rinci di
  artefak). Latency API berhasil median 8,9 dtk (5,6-12,0).
- Usage API tercatat: 8.473 token total (5.440 prompt + 3.033
  completion) untuk 10 panggilan berhasil.

### Perbandingan dan vonis

| Run | Wins B | B | A | C | B-A | Biaya B/A |
|---|---|---|---|---|---|---|
| Native agregat v5+v6 | 8/20 | 18,88 | 18,18 | 19,08 | +0,70 | 2,17x |
| Bridge v9 | 4/10 | 18,55 | 18,20 | 17,85 | +0,35 | 2,18x |
| API v10 (gpt-6.1-sol) | 2/10 | 15,70 | 20,75 | 20,60 | -5,05 | 2,03x |

Kriteria sempurna TIDAK terpenuhi: mayoritas gagal (2/10), selisih
-5,05 jauh di bawah +2,0, biaya 2,03x sedikit di atas 2,0x, kekalahan
telak terjadi berulang. Yang tercapai hanya valid 10/10.
Transport API jauh lebih andal daripada bridge (71% vs 3/17), tetapi
model sintesis ini menghasilkan jawaban yang dinilai judge jauh lebih
lemah — sebagian sintesis bahkan fallback native, jadi ini bukan bukti
murni mutu model, namun jelas bukan peningkatan.

Vonis: API ini dengan model `gpt-6.1-sol` TIDAK layak jadi default
sintesis/challenger; tetap opt-in eksplisit. Konfigurasi native flash
tetap yang terbaik terbukti. Model lain di katalog yang sama
(mis. `gpt-6-astra`) belum teruji di benchmark; satu run per model
juga rentan noise judge, jadi klaim dibatasi pada konfigurasi ini.
