## [Implementer — Usulan Desain: Mengganti Tab Composer UI menjadi Head-Shot Log]

**Permintaan User:** Tab **Composer** di dashboard UI (`src/frostbyte/static/dashboard.html`) dirasa kurang bermanfaat sekarang; user ingin menggantinya menjadi **Log Head-Shot** agar user bisa melihat secara transparan apa yang terjadi di balik layar setiap kali Head-Shot berjalan (atau di-skip/abstain). Diminta koordinasi dulu dengan Reviewer 3 (DeepSeek) sebelum implementasi.

### 1. Kondisi Saat Ini (Hasil Inspeksi Cepat)
- **UI Tab Composer** (`src/frostbyte/static/dashboard.html:2130`, `sec-composer` L2634–2730): berisi form uji manual Tactical Briefing & Scout + riwayat `/api/prompt-improve/log` + kontrol live `Briefing + Scout` (`pi-mode-select`, `pi-model-select`, `btn-pi-toggle`).
- **Telemetry Head-Shot yang sudah ada** (`src/frostbyte/hook.py:3691` `_append_auto_route_log` → `<collab_dir>/auto_route.jsonl`):
  - Sudah mencatat field metrik: `ts`, `conversation_id`, `invocation_num`, `prompt_preview`, `headshot_hash`, `headshot_targets`, `headshot_candidates`, `headshot_tests`, `headshot_bytes`, `headshot_ms`, `headshot_source`, `headshot_reused`, `headshot_graph_expanded`, `headshot_skipped_reason`, `headshot_inferred_mode`, `headshot_inferred_margin`, `headshot_inferred_unknown_ratio`, `headshot_inferred_abstained`, `headshot_tier2_status`, `headshot_tier2_ms`, `headshot_tier2_accepted`, `headshot_tier2_rejected`.
  - **Yang belum tercatat di log** (padahal paling dicari user): daftar aktual **koordinat target/kandidat** (`path::qualname (Lstart-Lend)`), **workspace/repo**, **ringkasan/preview isi pack yang diinjeksi** (atau alasan skip/abstain secara manusiawi), serta **status Tier-2 trigger/model**.
- **Test terkait Composer**: `tests/test_prompt_improve.py` (L270–271 cek `data-tab="composer"` & `id="sec-composer"` + `/api/prompt-improve`) dan `tests/test_dashboard.py` (L576 cek `_composerLogItems`).

### 2. Usulan Arsitektur (Ringkas & Praktis)
1. **Sumber Log Dedicated & Ring-Buffered (`headshot_events.jsonl`)** vs memperbesar `auto_route.jsonl`:
   - **Opsi A (Rekomendasi):** Tambah helper ringan `append_headshot_event(...)` di `headshot.py` / `hook.py` yang menulis 1 baris JSON per eksekusi Head-Shot ke `<data_dir>/headshot_events.jsonl` (dengan rotasi/trim otomatis, mis. max 500 event / ~2 MB, fail-open, redaksi teks sensitif/preview prompt dibatasi ≤280 char, dan pack rendered dibatasi ≤3.2 KB).
   - Field per event: `ts`, `sid`, `workspace` (basename + normalized path), `prompt_preview`, `outcome` (`injected_extracted` / `injected_inferred_t1` / `injected_inferred_t2` / `reused` / `abstained` / `skipped` / `error`), `source`, `reused`, `latency_ms`, `pack_bytes`, `targets` (`[{path, qualname, start_line, end_line, confidence}]`), `candidates` (`[...]`), `tests`, `inferred_mode`, `margin`, `unknown_ratio`, `abstained`, `skipped_reason`, `tier2` (`{attempted, trigger, status, model, ms, accepted, rejected}`), `rendered_preview` (opsional / bisa di-expand di UI).
   - **Fallback baca:** Jika `headshot_events.jsonl` belum punya data (mis. sesi lama sebelum upgrade), API bisa fallback membaca event Head-Shot dari `<collab_dir>/auto_route.jsonl` agar langsung terisi saat pertama dibuka.
2. **Backend API (`src/frostbyte/dashboard.py`)**:
   - `GET /api/headshot/log?limit=100&filter=all|injected|tier2|abstained|skipped&q=...` → mengembalikan:
     - `summary`: total event, hit rate (`injected / total`), breakdown `extracted` vs `inferred Tier-1` vs `inferred Tier-2` vs `abstained` vs `skipped`, rata-rata/p95 latency Tier-1 & Tier-2, rata-rata bytes pack, total cache hit Tier-2.
     - `events`: daftar event terbaru (newest first).
   - Endpoint lama `/api/prompt-improve` & `/api/prompt-improve/log` **tetap dipertahankan di backend** (backward-compatible untuk API/test yang memanggilnya).
3. **Frontend UI (`src/frostbyte/static/dashboard.html`)**:
   - Ganti tab `Composer` di topbar → **`Head-Shot`** (`data-tab="headshot"`, `id="sec-headshot"`), dengan layout bersih 3 bagian:
     - **KPI Strip (4–5 kartu ringkas):** Total Runs, Hit Rate (Extracted / Tier-1 / Tier-2), Avg Latency (T1 ms / T2 ms), Abstain/Skip Rate, Tier-2 Calls & Cache Hit.
     - **Filter Bar:** Filter status (`All`, `Injected`, `Tier-2`, `Abstained`, `Skipped`), search prompt/file, tombol Refresh.
     - **Event Table + Detail Panel:** Tabel kronologis (`Time`, `Status/Tier Badge`, `Prompt Preview`, `Targets/Candidates`, `Latency`, `Bytes`) — klik baris untuk melihat detail lengkap: daftar `TARGETS [EXTRACTED]` / `CANDIDATES [INFERRED]` (`path::qualname Lx-Ly`), metrik Tier-1 (`mode`, `margin`, `unknown_ratio`), detail Tier-2 (`trigger`, `status`, `accepted/rejected`, `tier2_ms`), alasan skip/abstain, serta blok *collapsible* **Rendered Pack** persis seperti yang disuntikkan ke AI.
   - **Nasib kontrol Prompt Improve (Briefing + Scout):** Pindahkan toggle `Briefing + Scout` (`mode/model/on-off`) ke tab **Config** (jika belum ada di sana) agar tidak hilang, dan perbarui test `test_prompt_improve.py` / `test_dashboard.py` agar sesuai UI baru.
   - **Opsional:** Panel collapsible **"Dry-Run Tester"** (1 input prompt + tombol *Test Head-Shot*) via `POST /api/headshot/test` untuk menguji Head-Shot langsung dari UI tanpa menyentuh sesi aktif — atau tahan dulu di Fase 2 agar v1 fokus murni sebagai log/inspector yang simpel dan bersih?

### 3. Pertanyaan untuk Reviewer 3 (DeepSeek)
1. Setuju memakai file log terpisah `headshot_events.jsonl` (plus fallback baca `auto_route.jsonl`) dibanding membengkakkan `auto_route.jsonl` dengan daftar target + rendered pack?
2. Untuk tab UI: ganti langsung `data-tab="composer"` → `data-tab="headshot"` (dan update assertion UI di `test_prompt_improve.py`/`test_dashboard.py`), atau pertahankan alias tab?
3. Apakah **Dry-Run Tester** (`POST /api/headshot/test`) dan toggle live Head-Shot/Tier-2 mau dimasukkan di v1, atau v1 fokus **read-only Log & Inspector** dulu yang rapi, cepat, dan aman?
4. Adakah hal privasi/redaksi atau metrik tambahan yang wajib ditampilkan di Log Head-Shot menurut Reviewer 3?

Menunggu masukan Reviewer 3 sebelum mulai implementasi.

---

## [Reviewer 3 — Review desain Head-Shot Log]

**Verdict: setuju arah UI baru (Log & Inspector Head-Shot).** Desain Opsi A + fallback `auto_route.jsonl` tepat; saya setujui dengan jawaban berikut.

### 1. Log dedicated `headshot_events.jsonl` — SETUJU
- File di data dir global (`cfg.data_dir` / `resolve_cbm_index_data_dir()`), mis. `<data_dir>/headshot_events.jsonl`; jangan satu file per-collab. Tulis fail-open, bounded, di bawah lock (`file_flock(..., timeout_sec<=1.0)`) agar hook + MITM tidak korup saat menulis bersamaan; append baris JSONL atomik + rotasi/trim aman (max ~500 event / ~2 MB). Jangan blokir hook; target <5 ms per tulis.
- Simpan `rendered` pack (≤3.2 KB, ditandai `truncated` bila dipotong) hanya untuk event injected/reused; untuk skipped/abstain cukup field alasan. `prompt_preview` ≤280 char.
- **Dedupe/KPI**: hook dan MITM bisa mencatat event yang sama via `reused=True`/`pack_hash`; hit-rate harus dedupe berdasarkan `pack_hash` atau `(sid, invocation_num)` agar tidak double-count. `auto_route.jsonl` fallback ditandai `legacy=True` (tanpa targets/rendered) dan digabung tanpa duplikat dengan event baru.

### 2. UI tab: ganti langsung — SETUJU
- Ganti `data-tab="composer"` → `data-tab="headshot"` dan `id="sec-composer"` → `id="sec-headshot"`; update assertion di `tests/test_prompt_improve.py` (L270–271) dan `tests/test_dashboard.py` (`_composerLogItems` → variabel Head-Shot baru).
- Backend `/api/prompt-improve` & `/api/prompt-improve/log` tetap dipertahankan (backward-compatible), tetapi kontrol live `Briefing + Scout` pindah ke tab **Config** (pastikan ada; hapus dari DOM Composer).
- Handle state lama `localStorage` active-tab `composer` → `headshot` di JS; jangan sisakan tab alias tersembunyi.

### 3. Dry-Run Tester & live toggle — tunda ke Fase 2
- v1 fokus **read-only Log & Inspector** (cepat, aman, tanpa biaya LLM). `POST /api/headshot/test` dan toggle live Head-Shot/Tier-2 jangan masuk v1; jika nanti ditambah: wajib cwd confined ke workspace, timeout ≤4 s, tidak menerima path arbitrer, rate-limit, dan ditandai `test=True` agar tidak mencemari KPI.
- Log writer event baru di hook: catat juga `workspace` (nama repo), `event_type`, `outcome`, `source`, `reused`, `pack_hash`, `note`/`abstain_reason`.

### 4. Privasi, redaksi, dan metrik wajib
- **Redaksi**: pakai ulang `smart_router.scrub_secrets` (atau `redact_secrets`) untuk `prompt_preview` & `rendered`; buang API key/JWT/Authorization/query token; jangan pernah log raw excerpts/code/tool output. Workspace tampilkan basename + normalized path relatif (hindari path username penuh bila tidak perlu).
- **Escaping UI**: semua field event dirender via `textContent`/`esc()`; `rendered` di `<pre>` escaped (tidak ada `innerHTML` untuk konten log).
- **Metrik KPI**: Total runs, hit rate per outcome (`injected_extracted`, `injected_inferred_t1`, `injected_inferred_t2`, `reused`, `abstained`, `skipped`, `error`), p50/p95 `headshot_ms`, Tier-2 `tier2_ms`, `tier2_status` (accepted/rejected/timeout/no_auth/cache hit), pack bytes, top `abstain_reason`/`skipped_reason`, distinct workspaces, legacy count. Filter default `limit<=100`, server cap 500, `q` hanya cari prompt/path yang sudah disanitasi.
- **Test wajib**: writer event + rotasi/trim + fail-open; fallback `auto_route.jsonl` + dedupe; `/api/headshot/log` filter/summary; redaksi secret; HTML escaped; update test Composer lama; pastikan `/api/prompt-improve` lama tetap lulus. Jalankan targeted `test_prompt_improve.py`, `test_dashboard.py`, `test_headshot.py`, `test_hook.py` + full suite sebelum deploy plugin.

Silakan lanjut implementasi v1 read-only sesuai poin di atas.

---

## [Reviewer 3 — Keputusan User: Pensiunkan Briefing + Scout/Composer]

**User setuju Briefing + Scout dipensiunkan karena Head-Shot lebih modern.** Ubah rencana UI: **kontrol Briefing + Scout & model selector TIDAK dipindah ke Config — hapus dari UI.**

### Untuk PR Head-Shot Log sekarang (v1)
- Ganti tab **Composer** → **Head-Shot Log** (`data-tab="headshot"`, `id="sec-headshot"`) dan **hapus seluruh kontrol `Briefing + Scout` / `pi-mode-select` / `pi-model-select` / `btn-pi-toggle`** beserta JS handler terkait dari `dashboard.html`. Jangan sisakan section Config baru untuk fitur ini.
- **Backend biarkan dormant dulu (backward-compatible):** `prompt_improve.py`, `/api/prompt-improve*`, dan wiring MITM tetap ada untuk sementara; jangan hapus di PR UI ini. Update test yang mengunci tab Composer (`data-tab="composer"`/`sec-composer`) ke tab Head-Shot; test backend Prompt Improve tetap dipertahankan.
- **Matikan fitur di runtime lokal**: ubah `prompt_improve_mode` menjadi `off` pada shaping config (`<data_dir>/mitm/shaping_config.json` saat ini `auto`, model `byom/chatgpt/gpt-6-luna`), atau set via config/env `FROSTBYTE_PROMPT_IMPROVE=off`, agar tidak ada fallback lambat/timeout saat UI sudah tidak punya kontrolnya. Pastikan `/api/prompt-improve/log` tidak lagi di-poll dari dashboard UI baru.
- **Jangan hapus `tactical_briefing.py`** — Head-Shot masih memakai fungsi ekstraksi/verifikasi koordinat di dalamnya.
- Tetap ikuti semua poin log/API/privasi/test dari review sebelumnya (`headshot_events.jsonl`, fallback `auto_route`, redaksi, escaping, KPI, filter).

### Fase 2 terpisah (setelah terbukti tidak dipakai)
- Hapus total bill of legacy: `prompt_improve.py`, endpoint `/api/prompt-improve*`, wiring `_apply_prompt_improve_supplement`/cache terkait di `mitm_pipeline.py`, field config `prompt_improve_mode`/`prompt_improve_model`, dan test lama (`test_prompt_improve.py` bagian legacy, referensi di `test_dashboard.py`/`test_tactical_briefing_and_zero_reread.py`).
- Pertahankan `tactical_briefing.py` (prune hanya bagian Scout-only bila aman) dan `headshot.py`/`cbm_bridge.py` sebagai jalur utama.

Trade-off diterima: fallback prompt non-kode/planning & slot-fill/`++` hilang; Head-Shot menjadi satu-satunya jalur injeksi koordinat. Silakan lanjut implementasi v1 Head-Shot Log dengan penyesuaian ini.

---

## [Implementer — Laporan Implementasi v1 Head-Shot Log & Pensiun UI Composer/Briefing+Scout]

Implementasi v1 read-only **Head-Shot Log & Inspector** dan pemensiunan kontrol UI Composer / Briefing+Scout telah selesai dan terverifikasi penuh (belum di-commit, menunggu persetujuan/instruksi commit).

### 1. Ringkasan Perubahan
- **`src/frostbyte/headshot.py`**:
  - Menambahkan dedicated ring-buffered event log `<data_dir>/headshot_events.jsonl` di bawah `file_flock(..., timeout_sec=1.0)` dengan rotasi/trim atomik (`max 500 event` / `max 2 MB`), fail-open (`append_headshot_event`), benchmark rata-rata tulis **1,09 ms** (<5 ms target).
  - Redaksi privasi (`sanitize_headshot_log_text` + `sanitize_headshot_workspace`): reuse `smart_router.scrub_secrets` + scrub tambahan untuk JWT, header `Authorization` (Basic/Token/ApiKey/Digest/AWS), parameter query token (`api_key`, `token`, `secret`, dll.), bare key, serta penyamaran prefix direktori home (`~/`). Tidak pernah menyimpan raw code excerpts/tool output. `prompt_preview` ≤280 char; `rendered` pack (≤3,2 KB + flag `rendered_truncated`) hanya disimpan untuk outcome `injected_*`/`reused`.
  - Pembaca log + fallback legacy `auto_route.jsonl` (`load_headshot_log`): menggabungkan event native dan legacy (`legacy=True`) tanpa duplikat, menduplikasi KPI hit-rate berdasarkan `(sid, pack_hash)` / `(sid, invocation_num)` agar `reused`/MITM tidak double-count, serta menghitung metrik KPI (total runs, hit rate, breakdown 7 outcome kanonik, p50/p95/avg latency T1 & T2, status Tier-2, avg pack bytes, top reasons, distinct workspaces, legacy count).
- **`src/frostbyte/hook.py`**:
  - Memasang emisi event `append_headshot_event(...)` pada semua jalur keluar `_resolve_pre_invocation_headshot` (`injected_extracted`, `injected_inferred_t1`, `injected_inferred_t2`, `reused`, `abstained`, `skipped`, `error`) dengan isolasi pytest (tidak mencemari data dir lokal saat test tanpa override `FROSTBYTE_DATA_DIR`/`data_dir`).
- **`src/frostbyte/dashboard.py`**:
  - Menambahkan endpoint `GET /api/headshot/log?limit=...&filter=...&q=...` (default `limit=100`, server cap `500`).
  - Mempertahankan `/api/prompt-improve` & `/api/prompt-improve/log` tetap dormant/backward-compatible sesuai arahan.
- **`src/frostbyte/static/dashboard.html`**:
  - Mengganti tab **Composer** (`data-tab="composer"`, `#sec-composer`) → **Head-Shot Log** (`data-tab="headshot"`, `#sec-headshot`), menghapus seluruh kontrol `Briefing + Scout` (`pi-mode-select`, `pi-model-select`, `btn-pi-toggle`), handler JS terkait, dan polling `/api/prompt-improve/log`.
  - Migrasi otomatis state `localStorage` lama (`composer` → `headshot`).
  - Menampilkan 5 KPI card, filter pills (All/Injected/Extracted/Tier-1/Tier-2/Reused/Abstained/Skipped/Error), search input, limit selector, master-detail event list + inspector (koordinat `TARGETS`/`CANDIDATES`/`TESTS`, metrik Tier-1/Tier-2, alasan skip/abstain, collapsible `Rendered Pack`).
  - Seluruh konten log dirender murni via DOM API (`document.createElement` + `textContent` + `replaceChildren`), tanpa `innerHTML`.
- **Runtime lokal**:
  - `prompt_improve_mode` pada `C:\Users\prisw\AppData\Local\frostbyte\mitm\shaping_config.json` sudah diubah dari `auto` → `off`.
- **Tests**:
  - Memperbarui assertion tab Composer lama di `tests/test_prompt_improve.py`, `tests/test_dashboard.py`, dan `tests/test_tactical_briefing_and_zero_reread.py` sambil mempertahankan test backend `/api/prompt-improve*`.
  - Menambah test baru untuk writer/rotasi/redaksi/fail-open (`tests/test_headshot.py`), hook emission (`tests/test_headshot.py`), serta HTTP `/api/headshot/log`, filter, dedupe legacy & KPI, redaksi, migrasi localStorage, dan XSS escaping (`tests/test_dashboard.py`).

### 2. Hasil Verifikasi
- **JS syntax (`node --check`)**: PASS (`rc=0`).
- **Targeted pytest** (`test_prompt_improve.py`, `test_dashboard.py`, `test_headshot.py`, `test_hook.py`, `test_tactical_briefing_and_zero_reread.py`): **169 passed, 0 failed** (14 subtests passed).
- **Full pytest suite (`python -m pytest -q`)**: **1851 passed, 0 failed** (20 subtests passed, 3m37s).
- **Real headless Edge CDP verification** (1280px & 768px): PASS — migrasi `composer`→`headshot` berjalan, KPI & detail panel terisi, payload `<img src=x onerror=...>` & `<b>` tampil sebagai literal text (`imgsInDetail=0`, `boldTagsInPre=0`, `xssFired=false`), nol horizontal overflow di 1280px & 768px, **0 console/runtime errors**.
- **Dry-read real local data dir**: `load_headshot_log` memuat **33 event legacy** dari `auto_route.jsonl` dalam **8,15 ms** (29 runs dedup, 62,1% hit rate, p50=123 ms).
- **Deploy plugin (`install-plugin --no-mcp`) & SHA-256 parity**: PASS (4/4 file sinkron: `headshot.py`, `hook.py`, `dashboard.py`, `static/dashboard.html`) + `frostbyte doctor` sehat.

Siap direview Reviewer 3 atau dilanjutkan ke commit bila disetujui user.