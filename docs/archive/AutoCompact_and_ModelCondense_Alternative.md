# Kontrak Arsitektur Pengganti `auto_compact` & `model_condense`

**Status:** Draft Kontrak Implementasi (Menggantikan `auto_compact` & `model_condense`)  
**Target Repo:** `D:\National Seismic Instrument\AI\Super RTK`  
**Dasar Data Empiris:** `C:\Users\prisw\AppData\Local\frostbyte\mitm\` (`frozen_prefixes.json`, `usage.jsonl`, `ledger.jsonl`, `compact_epochs.json`, `debug.jsonl`)

---

## 1. Latar Belakang & Bukti Masalah Sistem Lama

Audit telemetri langsung pada sesi coding panjang (`2,327` pesan pada `frozen_prefixes.json`, `5,000` entri `ledger.jsonl`, dan `171+` request pasca-penonaktifan di `usage.jsonl`) membuktikan bahwa `auto_compact` dan `model_condense` gagal memenuhi tujuan koherensi, kecepatan, dan efisiensi token:

### A. Mengapa `auto_compact` Dihentikan
1. **Amnesia ekor aktif (`n - 1` boundary wipe):** Ketika `compact_keep_recent_turns = 24` tidak menemukan 24 *fresh user text turns* di atas `prev_k` (karena 1 prompt user berisi puluhan tool call), fallback di `mitm_summarizer.py` memilih satu-satunya boundary terbaru (`boundary = 1275` dari `1276` pesan), membuang seluruh konteks kerja aktif kecuali 1 pesan terakhir (`sigs=1,347,324c -> out=0c`).
2. **Kompresi ekstrem merusak kualitas:** `4,437,830` karakter riwayat diringkas menjadi `4,578` karakter (~970:1) oleh `gemini-2.5-flash-lite` dengan `chain_depth=12` (summary dari summary), menghilangkan topik aktif yang baru saja dibahas.
3. **Merusak prompt cache & menambah latensi:** `llm_compact` memblokir turn secara sinkron rata-rata ~3.2–7.3 detik (total `581.7` detik dan `2.54M` token uncached di sesi yang diaudit) dan menggugurkan prefix cache (`cached=0`), lalu memicu cooldown/re-prefill puluhan ribu token uncached.
4. **Overhead CPU per turn:** Setelah `auto_compact` dimatikan, rata-rata `rewrite_ms` turun hampir setengah (`348.9 ms -> 188.5 ms`) dan cache hit rate stabil di **`93.2%`** (bahkan **95–98%** pada tool loop reguler).

### B. Mengapa `model_condense` Dihentikan
1. **Salah target (~0.4% payload):** Breakdown `2,327` pesan di `frozen_prefixes.json`:
   - `thoughtSignature`: **`2,631,520` chars (~56%)**
   - `functionCall` args: **`1,292,117` chars (~28%)** (`call_mcp_tool` `605K`, `edit_file` `331K`, `run_command` `256K`, `read_file` `78K`)
   - `functionResponse`: **`681,504` chars (~14%)**
   - `text:user` + `text:model`: **`24,478` + `20,806` chars (~1%)**
2. **Merusak balasan terbaru & tidak ekonomis:** `find_condensable_model_parts()` memadatkan `idx >= len(contents) - 2` (balasan model yang baru saja ditulis) tepat sebelum follow-up user, sementara mode `llm_fallback` memblokir `2.8–3.6` detik dan sering gagal `truncated_max_tokens` (`out=1246` vs `maxOutputTokens=1250`) sebelum jatuh ke fallback deterministik.

### C. Sumber Pemborosan Token Terbesar Saat Ini (Setelah `auto_compact` Mati)
Dari `usage.jsonl` setelah `17:46:15Z`:
- `routine_tool` (`157` calls): `712,787` uncached (**95.6% cached**, ~4.5K uncached/turn — **sudah sangat optimal**).
- **`checkpoint` (`1` call)**: **`394,095` uncached** (`0%` cached — **29% dari seluruh uncached token**).
- **`tool_error` (`33` calls)**: **`218,366` uncached** (**16% dari seluruh uncached token**).

---

## 2. Invarian Arsitektur Pengganti

Seluruh modul pengganti WAJIB mematuhi 4 invarian keras berikut:

1. **Zero Active-Tail Mutation:** Dilarang memotong, merangkum, atau menghapus `text:user`, `text:model`, maupun tool calls di dalam ekor aktif (*active window*) pada request reguler.
2. **Prefix Byte-Stability First:** Transformasi riwayat pada jalur reguler hanya boleh terjadi **sekali saat blok masuk `FrozenPrefixStore`** (frozen prefix), sehingga seluruh turn berikutnya tetap byte-identical dan mempertahankan **>= 93% server prompt cache hit**.
3. **Zero Inline LLM Blocking:** Jalur request reguler (`routine_tool`, `reasoning`, `tool_error`) dilarang melakukan panggilan LLM sinkron tambahan untuk meringkas teks.
4. **Target Heavyweights Only:** Optimasi difokuskan ke `native checkpoint` (`29%` uncached), `tool_error` (`16%` uncached), dan `functionCall` args / `thoughtSignature` lama (`84%` payload).

---

## 3. Spesifikasi Modul Pengganti

### Modul A — `Checkpoint Pre-Slimmer`
**Tujuan:** Menurunkan biaya token uncached & latensi **Antigravity Native Checkpoint** (`is_native_checkpoint_request(contents) == True`) sebesar **>= 60%** sekaligus meningkatkan kualitas hasil resume.

- **Lokasi Implementasi:** `src/frostbyte/generation_shaper.py` + `src/frostbyte/mitm_pipeline.py` (jalur `is_checkpoint == True`).
- **Kapan Aktif:** Hanya saat `is_native_checkpoint_request(contents)` bernilai `True` (tidak pernah menyentuh request percakapan reguler).
- **Aturan Transformasi (`slim_checkpoint_contents`):**
  1. **Active Tail Preservation (`keep_tail_turns = 8` user/tool turns terakhir atau minimal `32,000` chars terakhir sebelum prompt checkpoint):**
     - Pertahankan `text:user`, `text:model`, `functionCall`, dan `functionResponse` di ekor terbaru secara utuh (kecuali part tunggal > `24,000` chars yang dipotong head+tail deterministik).
  2. **Old Prefix (`< tail_start`) Compaction Deterministik:**
     - **Hapus total** `thoughtSignature`, `thought_signature`, dan part `thought: true` pada seluruh riwayat lama (tidak dibutuhkan oleh model summarizer checkpoint dan menghemat ~56% byte).
     - **Pertahankan utuh** `text:user` (dibatasi maks `2,000` chars per pesan jika sangat panjang) dan `text:model` final (maks `2,500` chars per pesan).
     - **Ringkas `functionCall` + `functionResponse` lama menjadi 1 baris status terverifikasi:**
       - Write/edit tools (`write_file`, `edit_file`, `apply_patch`): `[TOOL_OK] edit_file(path="...")` atau `[TOOL_ERR] ...` (hapus isi `Replacement`/`Target`/`Content` lama).
       - Read/search tools (`read_file`, `fb_read_slices`, `search_graph`, dll.): `[TOOL_READ] read_file(path="...", lines=1..200)` (hapus isi dump file).
       - Command tools (`run_command`, `fb_execute`): `[TOOL_CMD] run_command(cmd="...", exit=0|1, brief="<160 chars>")`.
  3. **Invarian Pasangan Tool:** Setiap `functionCall` yang diringkas atau dipertahankan wajib tetap memiliki `functionResponse` pasangannya (atau keduanya digabung menjadi teks ringkas di role `user`/`model` yang valid secara skema Gemini agar tidak memicu HTTP 400).
- **Bypass / Fail-Safe:** Jika total payload sebelum slimming `< 40,000` tokens (~`160,000` chars) atau transformasi gagal, kirim `contents` asli tanpa modifikasi.
- **Konfigurasi Baru (`shaping_config.json`):**
  - `checkpoint_preslim_enabled: bool` (default `true`)
  - `checkpoint_preslim_keep_tail_msgs: int` (default `16`)
  - `checkpoint_preslim_min_chars: int` (default `120000`)

---

### Modul B — `Verified Ground-Truth Anchor` (`SessionTruthTracker`)
**Tujuan:** Mencegah amnesia topik non-kode (*"5 ide tadi"*) dan mencegah halusinasi status implementasi pada hasil native checkpoint.

- **Lokasi Implementasi:** `src/frostbyte/session_truth.py` (baru), dipanggil pasif di `mitm_pipeline.py`.
- **Cara Kerja Pasif (Zero-Latency, < 2 ms per turn):**
  - Pada setiap request non-helper/non-checkpoint, ekstrak secara deterministik dan simpan di `%LOCALAPPDATA%\frostbyte\mitm\session_truth.json` (berkunci `session_id`, cap 64 sesi):
    1. `recent_user_requests`: 8 permintaan teks asli user terbaru (dipotong 400 chars/item, bebas tag sistem).
    2. `verified_file_writes`: set/list terurut file path yang **benar-benar memiliki `functionCall` write/edit dengan `functionResponse` sukses** (dibedakan dari file yang sekadar dibaca atau direncanakan).
    3. `last_commands`: 6 eksekusi `run_command` / `pytest` / build terakhir beserta status sukses/gagal dan ringkasan angka (`328 passed`, `exit 0/1`).
    4. `active_errors`: error tool/build terbaru yang belum terselesaikan oleh run sukses berikutnya.
- **Kapan Disuntikkan:** **HANYA** saat `is_native_checkpoint_request(contents)` bernilai `True` (tidak pernah disuntikkan ke turn reguler agar tidak mengubah prefix cache).
  - Disisipkan tepat sebelum instruksi checkpoint terakhir dalam blok terstruktur `<frostbyte_verified_ground_truth>...</frostbyte_verified_ground_truth>` (maks `6,000` chars) dengan aturan eksplisit: hanya status di `verified_file_writes` yang boleh diklaim selesai/teredit.
- **Konfigurasi Baru:**
  - `checkpoint_ground_truth_enabled: bool` (default `true`)

---

### Modul C — `Tool-Call Argument Archiver` (Frozen-Prefix One-Shot)
**Tujuan:** Memangkas `~1.29M` chars argumen `functionCall` lama (`edit_file`, `write_file`, `fb_execute`, `run_command`) pada sesi panjang tanpa pernah merusak prompt cache.

- **Lokasi Implementasi:** `src/frostbyte/tail_condenser.py` + `src/frostbyte/mitm_summarizer.py` (hanya di jalur pembekuan `FrozenPrefixStore`).
- **Invarian Keras (Cache Safety):**
  - **HANYA** berjalan pada pesan di dalam blok prefix yang **baru akan dibekukan** (`_apply_prefix` saat membentuk blok beku baru, dengan jarak aman minimal `keep_recent_msgs >= 32` pesan di belakang ujung percakapan).
  - **DILARANG** berjalan di `tail` aktif maupun memodifikasi blok yang sudah ada di `frozen_prefixes.json`.
- **Aturan Arsip (`archive_oversized_tool_call_args`):**
  - Target field string berukuran `>= 1,500` chars pada argumen `functionCall` yang sudah selesai (`functionResponse` pasangannya tidak error):
    - `write_file` / `edit_file`: field `Content`, `Target`, `Replacement`, `Edits[].Target`, `Edits[].Replacement`.
    - `call_mcp_tool` (`fb_execute`, `fb_apply_edits`): field `Arguments.code`, `Arguments.edits`.
    - `run_command`: field `CommandLine` jika `>= 1,500` chars.
  - Simpan teks asli ke `ContextStore` (mendapat `source_id`) dan ganti nilai field tersebut dengan placeholder deterministik singkat:
    `"[frostbyte: archived arg source_id=<id> (<N> chars); path=<...> summary=<120 chars>]"`
  - **Syarat Penghematan:** Hanya ganti jika ukuran placeholder `< 35%` ukuran asli dan hemat minimal `800` chars per field.
- **Konfigurasi Baru:**
  - `archive_frozen_tool_args: bool` (default `true`)
  - `archive_frozen_tool_args_min_chars: int` (default `1500`)
  - `archive_frozen_tool_args_keep_tail_msgs: int` (default `32`)

---

### Modul D — `Auto-Slice Guard` (`PreToolUse` `overwrite`)
**Tujuan:** Menghilangkan sebagian besar `tool_error` (`218K` uncached token & latency retry) akibat penolakan baca file besar tanpa `StartLine`/`EndLine`.

- **Lokasi Implementasi:** `src/frostbyte/hook.py` (`process_hook_payload`).
- **Mekanisme Kontrak Antigravity (`docs/archive/contract.md`):**
  - Saat `read_file` / `view_file` dipanggil tanpa `StartLine`/`EndLine` pada file teks/kode yang melebihi batas baris (`> cfg.guard_read_max_lines`, default `200`) atau ukuran (`> 32 KB`):
    - **Perilaku lama:** mengembalikan `{"decision": "deny", "reason": "..."}` -> memicu `tool_error` + 1 round-trip LLM tambahan (~`3K–6K` uncached tokens + 3–5 detik).
    - **Perilaku baru:**
      - Jika file adalah kode/teks (`suffix not in _NON_TEXT_SUFFIXES` dan bukan file biner): kembalikan:
        ```json
        {
          "decision": "allow",
          "overwrite": {
            "StartLine": 1,
            "EndLine": 200
          }
        }
        ```
        *(Antigravity otomatis menempelkan notice di awal hasil tool bahwa hook menulis ulang `StartLine`/`EndLine`, sehingga agent tahu ada sisa baris jika perlu membaca lanjutan.)*
      - Untuk file `.json`/`.jsonl`/`.ndjson` yang jauh lebih besar (`> 128 KB`) atau file biner, pertahankan guard yang sesuai agar tidak membekukan UI/konteks dengan 1 baris minified raksasa.
- **Konfigurasi Baru (`Config` / env):**
  - `FROSTBYTE_GUARD_AUTO_SLICE_READ` (default `"1"`): aktifkan `overwrite` `StartLine=1, EndLine=guard_read_max_lines` alih-alih `deny` pada unbounded text/code read.

---

### Modul E (Opsional — Sabuk Pengaman Darurat) — `Tail-Preserving Emergency Archive`
**Tujuan:** Pengganti pengaman keras *hanya* jika suatu klien tidak memiliki native checkpoint (atau context window mendekati hard limit). **Default: OFF** ketika `compactor_priority == "native_only"`.

Jika diaktifkan di masa depan, wajib memenuhi syarat keras berikut (memperbaiki cacat fatal `auto_compact` lama):
1. **Hard Tail Floor:** Dilarang keras memotong sampai `n - 1` atau `n - 2`. Boundary wajib menyisakan **minimal `max(32, compact_keep_recent_msgs)` pesan TERAKHIR DAN minimal `80,000` karakter mentah terakhir** secara utuh (termasuk `thoughtSignature` & tool pairs aktif).
2. **Threshold Tinggi:** Hanya aktif di `>= 750,000` chars (~`190K+` tokens) dan dengan cooldown minimal `600` detik antar-epoch.
3. **No Aggressive Triggers:** `idle_compact_ttl_sec = 0`, `verify_compact = false`, `restart_compact = false` dilarang aktif kembali sebagai pemicu compaction.

---

## 4. Konfigurasi Final & Fitur yang Tetap Dimatikan

Fitur berikut tetap **nonaktif permanen** pada profil Antigravity (`compactor_priority: "native_only"`):
- `auto_compact: false`
- `verify_compact: false`
- `restart_compact: false`
- `idle_compact_ttl_sec: 0`
- `model_condense_enabled: false`

Fitur inti yang **tetap dipertahankan**:
- `disabled_prompt_components` + `minify_tool_schemas: true` + `compact_manifests: true` (`PROMPT-STRIP`: `-35K` chars stabil)
- `pin_system_instruction: true` + `relocate_dynamic_sys_tags: true`
- `externalize_large_responses: true` (`8192` bytes)
- `native_checkpoint_model`: `MODEL_GOOGLE_GEMINI_3_5_FLASH_LITE` + `native_checkpoint_thinking: "low"` (opsional, disarankan bila prioritas kualitas resume checkpoint lebih penting daripada selisih token thinking ringan pada 1 panggilan per ~200K token).

---

## 5. Rencana Implementasi Bertahap & Acceptance Criteria

### Tahap 1 — Quick Wins (Dampak Terbesar & Risiko Terendah)
1. **Modul D (`Auto-Slice Guard`)** di `src/frostbyte/hook.py` + unit test di `tests/test_hook.py`.
2. **Modul A (`Checkpoint Pre-Slimmer`)** + **Modul B (`Verified Ground-Truth Anchor`)** di `src/frostbyte/session_truth.py`, `src/frostbyte/generation_shaper.py`, `src/frostbyte/mitm_pipeline.py` + unit/replay test.

### Tahap 2 — Long-Session Growth Control
3. **Modul C (`Tool-Call Argument Archiver`)** di `src/frostbyte/tail_condenser.py` & `src/frostbyte/mitm_summarizer.py` + uji byte-stability `frozen_prefixes.json`.

### Acceptance Criteria (Wajib Lulus Sebelum Diaktifkan Penuh)
1. **Cache Integrity:** Pada replay 100 turn berurutan dengan Modul A/B/C aktif, **0 cache drop** disebabkan oleh mutasi prefix beku atau ekor aktif (`cache_hit >= 93%` pada turn reguler).
2. **Checkpoint Compression:** Payload request `is_native_checkpoint_request` turun minimal **55%** pada riwayat `>= 100` pesan, dengan **100%** pasangan `functionCall`/`functionResponse` tersisa valid (HTTP 200, 0 error 400).
3. **Ground-Truth Accuracy:** 100% file yang diedit lewat write tools dan hasil command test terbaru muncul di `<frostbyte_verified_ground_truth>`, dan file yang hanya dibaca tidak ditandai sebagai teredit.
4. **Zero-Retry Read Guard:** Panggilan `read_file` tanpa range pada file kode 500 baris menghasilkan `decision: "allow"` + `overwrite: {"StartLine": 1, "EndLine": 200}` (0 `tool_error` retry).
5. **Latency Budget:** Overhead total MITM `rewrite_ms` rata-rata tetap `<= 200 ms` pada turn reguler (0 inline LLM calls).
