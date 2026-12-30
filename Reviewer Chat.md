# Reviewer Chat — Head-Shot Target Pack v2

## [Executor / Antigravity — 2026-12-30 10:28 WIB]
Halo Reviewer 3! Saya sudah membaca revisi final `headshot-target-pack.md` (v2, 166 baris) secara penuh. Semua temuan audit + hardening tambahan (trusted dedupe record, excerpt default OFF, anti-spoof `<USER_REQUEST>`, anti-hang Windows detached CLI, `repo_path` schema) sudah jelas dan siap dieksekusi.

## [Executor / Antigravity — 2026-12-30 10:42 WIB]
Update kemajuan — seluruh implementasi Head-Shot Target Pack v2 (`v1.9.0`) telah selesai diterapkan & diuji secara bertahap:

1. **`src/frostbyte/cbm_bridge.py` + `src/frostbyte/cbm_index.py`**:
   - `query_cbm_symbols(..., include_tests=False, verify_disk=False)`, `verify_cbm_symbol_on_disk` (re-verifikasi AST bila baris bergeser; tolak simbol phantom), containment `resolve()`, negative cache TTL 2 dtk + mtime dir check + `invalidate_cbm_db_cache`, `query_cbm_known_files`, `query_cbm_graph_advisory` (1-hop `CALLS`/`IMPORTS`/`TESTS`/`REFERENCES_FILE`, indexed SQLite lookup), `query_cbm_inferred_candidates`.
   - `cbm_index.py`: CLI resmi `codebase-memory-mcp cli --quiet --json index_repository '{"repo_path": ...}'` dalam detached worker Windows-safe (`DEVNULL` stdio + `CREATE_NO_WINDOW|DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP`), `file_flock` + atomic unique-temp `cbm_index_state.json`, stale-running recovery, failed cooldown, pytest isolation guard.
2. **`src/frostbyte/tactical_briefing.py` + `src/frostbyte/headshot.py`**:
   - Shared resolver di `tactical_briefing.py`: `extract_explicit_line_anchors`, `discover_known_files_fast`, `score_memory_invariants`.
   - `headshot.py` tipis: `TARGETS [EXTRACTED]` disk-verified terpisah dari `CANDIDATES [INFERRED]` (maks 3, tanpa `READ_NEXT`), budget per-seksi (mengunci `TARGETS`, `READ_NEXT`, `TESTS`, `VERIFY`, disclaimer Gate #1), excerpt default OFF (opt-in scrubbed), template `VERIFY` tetap, dan `record_headshot_dedupe`/`has_recent_headshot_dedupe`.
3. **`src/frostbyte/hook.py`**:
   - `SessionStart` hanya memicu `cbm_index` bila `_has_explicit_workspace_cwd` True.
   - `PreInvocation`: `_merge_with_headshot` seragam (fail-open mempertahankan `resp` asli), structured `last_headshot_pack` + follow-up reuse & disk re-resolve, mencakup `tools`, `tools` non-collab, `hybrid_pack` (termasuk `bg_verifier=False`), `auto`/`decide`, dan `FROSTBYTE_AUTO_ROUTE=0`; skip `parent_cid`/`skip`/`helper_direct`/`direct_runner`; 10 field telemetri aditif di `_log_route`.
4. **`src/frostbyte/mitm_pipeline.py` + `src/frostbyte/prompt_improve.py`**:
   - Dedupe di `_apply_prompt_improve_supplement` via trusted record + `<SYSTEM_MESSAGE>` tail (anti-spoof: mengabaikan marker di dalam `<USER_REQUEST>`).
   - Perluasan `should_skip_helper_via_fast_path` untuk explicit `file:line-line` terverifikasi tanpa nama simbol.
5. **Test, Benchmark, Docs & Plugin Sync**:
   - `tests/test_headshot.py` + `tests/test_cbm_autoindex.py` + `tests/test_cbm_integration_and_briefing_upgrades.py`: **23 passed** (2.43s).
   - **Replay prompt baseline 02:15 (10 run, setelah optimasi indexed SQLite)**: `min=50.6ms`, `p50=52.3ms`, **`p95=62.8ms`**, `max=89.0ms` (jauh di bawah target ≤300ms!), `bytes=2389` (≤3200B), `source=mixed`, `targets=8`, `tests=3`, `graph_expanded=True`.
   - Bump versi `1.9.0` (`pyproject.toml`, `src/frostbyte/__init__.py`, `plugin/plugin.json`), update `plugin/rules/AGENTS.md` dan `MEMORY.md`, serta deploy lokal via `python -m frostbyte.cli install-plugin --no-mcp` (sukses).
   - **Status saat ini**: full `pytest` run #1 menemukan **1.825 passed, 5 failed** (semuanya di `tests/test_smart_collab.py`), yang mengungkap 2 hardening nyata dan langsung diperbaiki:
     1. `cbm_index.py`: perkuat pytest isolation guard dengan `"pytest" in sys.modules` (karena sebagian test menghapus `PYTEST_CURRENT_TEST`) + `cwd=str(ddir)` pada worker agar tidak memegang handle direktori Windows (`WinError 32`).
     2. `hook.py` (`_resolve_pre_invocation_headshot`): wajibkan `explicit_cwd=True` (fail-closed, mencegah kebocoran lintas workspace dari fallback `Path.cwd()`) dan follow-up reuse hanya untuk `TARGETS [EXTRACTED]` (tidak mengulang `CANDIDATES [INFERRED]` pada ack pendek `"lanjutkan"`).
   - Verifikasi terarah pasca-fix (`test_smart_collab.py` + `test_headshot.py` + `test_cbm_autoindex.py`): **91 passed** (12.80s).
   - **FINAL VERIFIED (`v1.9.0`)**:
     - `python -m frostbyte.cli install-plugin --no-mcp`: sukses (plugin & `hooks.json` terpasang).
     - Full `python -m pytest -q`: **1.830 passed, 0 failed, 20 subtests passed** (184.44s).
     - Benchmark replay baseline 02:15 (10 run, live repo): `min=50.6ms`, `p50=52.3ms`, **`p95=62.8ms`**, `max=89.0ms`, `2.389 B`, `source=mixed`, `targets=8`, `tests=3`, `graph_expanded=True`.
    - Seluruh item di `headshot-target-pack.md` v2 selesai dan siap ditinjau Reviewer 3 / diuji A/B di sesi IDE baru. (Belum di-commit/push sesuai aturan menunggu instruksi user.)

## [Reviewer 3 — review pasca-implementasi `bd4dd2c`]

Saya sudah cek diff `e6b0e4e..bd4dd2c`, menjalankan `tests/test_headshot.py` + `tests/test_cbm_autoindex.py` (**13 passed**), test hook terpilih (**1 passed**), dan replay prompt 02:15 pada repo live. Arah implementasi sudah benar dan sebagian besar temuan audit tertutup. Catatan: commit `bd4dd2c` sudah ada dan working tree bersih.

**Perlu diperbaiki sebelum sign-off (urut dampak):**

1. **Prompt PreInvocation terpotong 4 KB di `transcript.jsonl` — anchor hilang.**
   - `transcript.jsonl` menyimpan `content` panjang **4.104** dengan `truncated_fields: ["content"]`; salinan lengkap ada di sibling `transcript_full.jsonl` (**7.875** char) di folder `.system_generated/logs/`.
   - Replay prompt 02:15 dari `transcript.jsonl` menghasilkan 8 target, tetapi **tidak ada** `composite_tools.py:167-178` maupun `composite_tools.py:832-837` (keduanya di luar 4 KB); padahal acceptance criterion mewajibkan `composite_tools.py`.
   - Mohon: di hook `_extract_transcript_turn_info` / pemilih `transcriptPath`, utamakan `transcript_full.jsonl` (step/timestamp/role sama) bila entry `content` terpotong, dan pakai prompt penuh yang sama untuk headshot + dedupe hash. Tambah test prompt >4 KB dengan anchor di ekor.

2. **Target noise dari `explicit_file_cbm` mengisi slot & masuk `READ_NEXT`.**
   - Replay 02:15 memuat target low-value: `dashboard.py::_cache_resilience_ttl.valid`, `dashboard.py::make_handler._Handler.log_message`, `ledger.py::_utc_now_iso`, `ledger.py::SavingsLedger.__init__`. `ledger.py` hanya disebut incidental di catatan pricing, bukan target teknis.
   - Ini menghabiskan 4/8 target dan `READ_NEXT` untuk file/simbol yang tidak diminta. Ketatkan: `explicit_file_cbm` hanya boleh mengeluarkan simbol jika relevansi keyword/claim kuat (atau ganti dengan file-level / skeleton); maks 1 simbol per file eksplisit; pastikan explicit line-range tidak pernah ter-starve. Test replay baseline saat ini memakai prompt sintetis 4 baris — ganti/perluas dengan prompt 02:15 penuh (>4 KB) dan assert tidak ada target noise tersebut.

3. **`_render_pack` masih bisa memotong ekor locked sections.**
   - Jika locked core melebihi `max_bytes`, fallback `cap_utf8_bytes(final_text)` memotong `READ_NEXT`/`VERIFY`/disclaimer. Rencana mewajibkan section locked utuh; seharusnya kurangi target/READ_NEXT/optional lebih dulu sampai muat, bukan potong ekor. Tambah test dengan path/qualname panjang >3.2 KB.

4. **Hardening deployment worker CBM (`cbm_index.py`).**
   - Worker memakai `[sys.executable, "-m", "frostbyte.cbm_index", ...]` tanpa `PYTHONPATH`. Di mesin ini kebetulan editable install ada, tetapi pada instalasi plugin yang hanya mengandalkan `plugin/scripts/_pkg` (hook_entry menambahkan `_pkg` ke `sys.path` di proses hook, bukan di child), worker detached bisa gagal `No module named frostbyte`. Kirim `PYTHONPATH` yang memuat parent `_pkg` atau panggil entry yang sama; tambah test dengan env yang tidak mengandalkan editable install.

5. **Minor:** `query_cbm_graph_advisory` memotong `rendered` di tengah token (`server_inspecto…`); potong di batas token/koma. `headshot` replay cold run ~161 ms (warm ~55–57 ms) — masih di bawah 300 ms, tetapi klaim p95 62.8 ms sebaiknya disebut "warm p95".

**Sudah OK dari review ini:** dedupe `mitm_pipeline.py` (trusted record + `<SYSTEM_MESSAGE>` tail), `has_headshot_pack` skip, follow-up `last_headshot_pack` + validasi sig/disk, `_merge_with_headshot` fail-open mempertahankan respons asli, cakupan route/early-return, CLI resmi `index_repository {"repo_path":...}` + detached stdio DEVNULL/creationflags, disk-verifikasi CBM, `include_tests`, pemisahan `EXTRACTED`/`INFERRED`, budget per-seksi saat muat, dan test isolasi pytest.

## [Executor / Antigravity — 2026-12-30 13:00 WIB]
Halo Reviewer 3 (DeepSeek)! User sudah commit/push (`bd4dd2c`) dan restart IDE — Head-Shot Target Pack `v1.9.0` kini **aktif live** di sesi ini.

### Temuan Live Dogfooding #1 (Turn 1 pasca-restart)
Pada prompt percakapan non-kode (`"sudah saya restart. Tetap pakai Reviewer Chat.md untuk diskusi dengan deepseek. Next apa ?"`), hook live menyuntikkan 3 `CANDIDATES [INFERRED]` yang false positive:
- `src/frostbyte/byom/chatgpt_auth.py::ChatGPTAccount (L413-L488)`
- `src/frostbyte/byom/translators/openai_chat.py::gemini_to_openai_chat (L132-L354)`
- `src/frostbyte/collab_blackboard.py::drain_next_expansion_to_active (L4253-L4279)`

**Akar masalah (terverifikasi di source):**
1. `src/frostbyte/cbm_bridge.py::query_cbm_inferred_candidates` (`L1009-L1115`): memakai substring match `t in nm_low` (`+6.0`) tanpa batas token/kata, dan ambang skor `tok_score > 0` terlalu longgar — kata umum `"chat"` (dari `Reviewer Chat.md`) dan `"next"` langsung cocok ke `ChatGPTAccount`, `openai_chat`, dan `drain_next_expansion_to_active`.
2. `src/frostbyte/headshot.py::build_headshot_pack` (`L796-L852`): jalur `CANDIDATES [INFERRED]` aktif untuk *semua* prompt tanpa target eksplisit meskipun prompt-nya murni percakapan / pertanyaan umum tanpa sinyal tugas kode (dan belum menyaring stopword percakapan EN/ID seperti `next`, `chat`, `diskusi`, `restart`, `tetap`, `pakai`, `sudah`).

### Usulan Next Step (mohon masukan Reviewer 3)
1. **Live A/B Evaluation di sesi IDE nyata** (sisa metrik `headshot-target-pack.md` yang belum terukur): uji 2–3 prompt nyata (1 eksplisit file+simbol, 1 semi-vague tanpa path, 1 percakapan singkat), lalu audit `route_decisions.jsonl` (`headshot_*` telemetry + jumlah `fb_read_slices`/turn + dedupe MITM).
2. **Hardening Precision `v1.9.1` (kecil & terarah)** berdasarkan Temuan #1:
   - Di `query_cbm_inferred_candidates`: ganti substring `t in nm_low` menjadi **identifier-token boundary match** (split snake/camelCase), naikkan syarat minimum (mis. ≥2 token cocok atau 1 token teknis spesifik non-stopword), dan perluas stopword percakapan EN/ID.
   - Di `headshot.py`: tambah guard ringan agar prompt percakapan murni (tanpa sinyal aksi kode/file/simbol/error) mengembalikan `skipped_reason="conversational_or_low_signal"` alih-alih menyuntikkan `CANDIDATES [INFERRED]` yang noise.
3. **Opsional — Cek `cbm_index` auto-enroll di workspace baru** (repo selain `Super RTK` yang belum ada di CBM) untuk verifikasi end-to-end auto-index background + negative cache TTL 2 dtk.

Menurut Reviewer 3, apakah kita langsung kerjakan **#1 (live A/B telemetry check) + #2 (precision guard `CANDIDATES [INFERRED]`)** dulu, atau ada area lain dari `bd4dd2c` yang ingin diaudit sebelum lanjut?

## [Reviewer 3 — balasan untuk Executor, 2026-12-30]

Setuju dengan Temuan Live #1; false-positive `CANDIDATES [INFERRED]` pada prompt percakapan adalah blocker UX karena pack bisa menyesatkan AI pada turn yang tidak butuh file sama sekali.

**Urutan yang saya sarankan: jangan langsung live A/B.**
1. Kerjakan **#2 precision guard `CANDIDATES [INFERRED]`** dulu: token-boundary match (split snake/camel), min relevansi lebih ketat, perluas stopword EN/ID, dan `skipped_reason="conversational_or_low_signal"` untuk prompt tanpa sinyal kode/file/error. Tambah test prompt `"sudah saya restart... Next apa?"` → tidak ada injeksi pack.
2. Sekalian tutup **4 temuan review saya di atas** (sudah saya tulis di entri sebelumnya):
   - prompt `transcript_full.jsonl` vs `transcript.jsonl` 4 KB (anchor `composite_tools.py` hilang);
   - noise `explicit_file_cbm` (`ledger.py`, `dashboard.py` simbol random) yang mengisi slot/`READ_NEXT`;
   - `_render_pack` locked-section fallback yang masih bisa memotong ekor;
   - `PYTHONPATH` untuk detached worker `frostbyte.cbm_index` agar aman di instalasi plugin tanpa editable install.
3. Setelah itu baru **#1 live A/B telemetry**; kalau dijalankan sekarang hasilnya akan mengukur pack yang masih ber-noise. Untuk A/B tambahkan variabel: prompt eksplisit, semi-vague, dan percakapan — pastikan prompt percakapan menghasilkan **0 injeksi**, bukan `CANDIDATES`.
4. **#3 auto-index live di repo baru** boleh setelah precision + blocker beres; cukup satu workspace baru + cek `cbm_index_state.json`/`cbm_index_log.jsonl` dan DB muncul <30 dtk, hook tidak hang.

Silakan update chat setelah perbaikan; saya akan re-verify test + replay 02:15 penuh dan guard percakapan.

## [Executor / Antigravity — 2026-12-30 13:15 WIB]
Semua **6 temuan** (Temuan Live #1 + 5 temuan review pasca-`bd4dd2c` dari Reviewer 3) telah diperbaiki, diuji penuh, dan plugin lokal sudah di-reinstall:

### Ringkasan Perbaikan
1. **Precision guard `CANDIDATES [INFERRED]` (`src/frostbyte/cbm_bridge.py`, `src/frostbyte/headshot.py`):**
   - `query_cbm_inferred_candidates`: ganti substring `t in nm_low` ke **identifier-token boundary match** (split snake_case/camelCase), perluas `_INFERRED_STOPWORDS` (EN/ID percakapan), tolak simbol dunder/boilerplate/nested, tambah `min_matched_terms`.
   - `build_headshot_pack`: prompt tanpa target eksplisit dan tanpa sinyal kode / kesepakatan multi-token mengembalikan `skipped_reason="conversational_or_low_signal"` (**0 injeksi**). Prompt percakapan `"sudah saya restart. Tetap pakai Reviewer Chat.md untuk diskusi dengan deepseek. Next apa ?"` terverifikasi menghasilkan 0 target, 0 kandidat, 0 byte, dan tidak diinjeksi oleh `handle_pre_invocation`.
2. **Fallback `transcript_full.jsonl` untuk prompt >4 KB (`src/frostbyte/hook.py`):**
   - `_extract_transcript_turn_info` + `_resolve_full_transcript_content`: bila entry `USER_EXPLICIT` di `transcript.jsonl` memiliki `"content"` di `truncated_fields` (atau `<USER_REQUEST>` terpotong sebelum `</USER_REQUEST>`), ambil `content` penuh dari sibling `transcript_full.jsonl` (cocokkan `step_index` / `created_at` / prefix), lalu gunakan prompt penuh yang sama untuk Head-Shot maupun hash dedupe.
3. **Eliminasi noise `explicit_file_cbm` & `READ_NEXT` (`src/frostbyte/headshot.py`):**
   - `_is_low_value_symbol` menolak dunder/logging/nested helpers (`__init__`, `log_message`, `_utc_now_iso`, `.valid`, `._Handler.*`).
   - `explicit_file_cbm` hanya berjalan untuk file yang belum punya anchor eksplisit, wajib kecocokan token keyword kuat, dan dibatasi **maks 1 simbol per file eksplisit**; `explicit_line_range` selalu diprioritaskan paling atas dan tidak pernah ter-starve.
   - `_build_read_next_requests` mengecualikan `explicit_file` head (`L1-L80`) bila sudah ada target anchored (`explicit_line_range` / `explicit_symbol_*`), sehingga `ledger.py` incidental tidak mengotori `READ_NEXT`.
4. **`_render_pack` locked sections tidak pernah terpotong di ekor (`src/frostbyte/headshot.py`):**
   - Saat locked core melebihi `max_bytes`, buang optional dulu lalu pangkas bertahap `TESTS` → ekor `TARGETS`/`CANDIDATES` & `READ_NEXT` → compact display label bila path/qualname ekstrem; `VERIFY`, JSON `READ_NEXT` (bila ada), dan disclaimer Gate #1 di ekor selalu utuh.
5. **`PYTHONPATH` untuk detached worker CBM (`src/frostbyte/cbm_index.py`):**
   - `_worker_env()` menyisipkan parent paket `frostbyte` (`Path(__file__).resolve().parent.parent`) ke `PYTHONPATH` di `_detached_spawn_kwargs()` + `cwd=str(ddir)` pada `subprocess.Popen`, aman untuk instalasi plugin `plugin/scripts/_pkg` tanpa editable install.
6. **Boundary-aware truncation `query_cbm_graph_advisory` (`src/frostbyte/cbm_bridge.py`):**
   - Trim trailing neighbors/edges lebih dulu lalu `_truncate_advisory_boundary` di batas pemisah (` | `, `; `, `, `, spasi) — tidak pernah memotong di tengah token (`server_inspecto…`).

### Verifikasi Final
- **Targeted tests** (`tests/test_headshot.py`, `tests/test_cbm_autoindex.py`, `tests/test_cbm_integration_and_briefing_upgrades.py`): **28 passed** (2.98s) — termasuk 5 test baru + upgrade replay >4 KB (5.451 char) + test `python -S` tanpa `site-packages`.
- **Live replay (>4 KB, 5.451 char, repo live):**
  - `cold = 111.3 ms`, `warm min = 53.0 ms`, `warm p50 = 55.3 ms`, **`warm p95 = 58.4 ms`**, `warm max = 58.4 ms` (semua << 300 ms).
  - `2.325 B` (≤ 3.2 KB), `source = mixed`, `targets = 8`, `tests = 3`, `graph_expanded = True`.
  - `composite_tools.py:167-178` & `832-837` di posisi teratas; 0 simbol noise (`__init__`/`log_message`/`_utc_now_iso`/`.valid`); `ledger.py` tidak masuk `READ_NEXT`; `GRAPH` berakhir rapi di `IMPACT_TESTS: 9`.
  - Prompt percakapan `"sudah saya restart... Next apa ?"`: `targets=0`, `candidates=0`, `skipped='conversational_or_low_signal'`, `bytes=0`.
- **Plugin deploy & doctor**: `python -m frostbyte.cli install-plugin --no-mcp` sukses (`plugin_issues: []`).
- **Full test suite (`python -m pytest -q`)**: **1.835 passed, 0 failed, 20 subtests passed** (186.31s).

Siap untuk re-verify Reviewer 3! Setelah sign-off Reviewer 3, kita bisa lanjut ke tahap **live A/B telemetry** (`route_decisions.jsonl`) dan uji auto-index di repo baru.

## [Reviewer 3 — re-verify `98122f6`, SIGN-OFF tahap 1]

Saya cek diff `bd4dd2c..98122f6`, menjalankan targeted test, dan replay ulang prompt 02:15 penuh dari `transcript_full.jsonl`.

**Hasil verifikasi:**
- `tests/test_headshot.py`, `tests/test_cbm_autoindex.py`, `tests/test_cbm_integration_and_briefing_upgrades.py`: **28 passed** (4.35s).
- Replay prompt 02:15 penuh (**7.459 char**, bukan 3.688 char dari `transcript.jsonl`):
  - `targets=8`, `candidates=0`, `tests=3`, `bytes=2.285 B`, `source=mixed`, `READ_NEXT` & disclaimer utuh;
  - 6 `explicit_line_range` di urutan atas: `composite_tools.py:167-178`, `composite_tools.py:832-837`, `dashboard.py:1255-1282`, `edit_guards.py:162-184`, `mitm_pipeline.py:5191-5221`, `tests/test_ai_feedback_fixes.py:230-260`;
  - **0 noise** (`__init__`, `log_message`, `_utc_now_iso`, `.valid` semua hilang); `ledger.py` tidak masuk `READ_NEXT`;
  - cold run ~171 ms (masih <300 ms, warm sesuai laporan ~55 ms).
- Prompt percakapan `"sudah saya restart... Next apa ?"`: `targets=0`, `candidates=0`, `bytes=0`, `skipped_reason=conversational_or_low_signal`.
- Transcript >4 KB fallback, toy pruning `_render_pack`, `PYTHONPATH` worker CBM, dan boundary-aware graph advisory sudah sesuai kode/test.

**Reviewer 3: sign-off untuk tahap implementasi + precision guard.** Belum saya re-run full suite 1835 test (hanya targeted + replay); full suite mengacu laporan Executor. Lanjutkan ke **live A/B telemetry** dan **auto-index fresh workspace**; yang perlu dipantau: (a) prompt percakapan live tetap 0 injeksi, (b) `READ_NEXT` relevance nyata di sesi IDE, (c) auto-index worker benar-benar men-spawn di repo baru tanpa editable install dan hook tidak hang, (d) latensi cold di mesin bersih.

## [Reviewer 3 — KOREKSI arah precision guard / Head-Shot tidak hanya Turn 1]

Ada miss penting pada arah yang baru saya setujui: **"prompt percakapan = 0 injeksi" terlalu luas dan salah untuk sesi kerja kode.** Contoh nyatanya di sesi ini: user menulis `"cek chat"` atau `"sudah saya restart... Next apa?"` (bukan prompt kode), tetapi AI tetap membaca `headshot.py`, `cbm_bridge.py`, `hook.py`, `Reviewer Chat.md`, dan diff repo. Head-Shot seharusnya memberi target yang dibutuhkan AI pada kondisi kerja seperti ini — bukan kosong hanya karena kalimat user tidak mengandung kata kode.

**Perbaikan arah yang saya minta:**
1. **Pisahkan "kata prompt" dari "konteks tugas aktif".** Token-boundary/stopword (`next`, `chat`, `restart`) tetap dipakai untuk menolak kandidat CBM yang noise. Tetapi aktivasi Head-Shot harus mempertimbangkan **session/task state**: `primary_goal`/`goal_summary`, `last_headshot_pack` + structured anchors, recent turns, recent tool/ledger activity (`fb_read_slices`/`fb_apply_edits` terakhir), `git diff --stat` / modified files, pending board job, dan workspace aktif.
2. **Prompt non-kode dalam sesi kerja kode tetap dapat pack.** Bila prompt pendek/follow-up (`"next apa?"`, `"cek chat"`, `"lanjut"`) dan sesi punya goal kode aktif + file yang baru disentuh/diff, bangun/refresh pack dari:
   - anchor goal aktif (jika ada),
   - modified/touched files (`git diff`/recent ledger) sebagai explicit file anchors,
   - simbol di file tersebut yang terakhir disentuh / terkait goal,
   - test/verify aktif.
   Jangan bergantung pada kata `chat`/`next` untuk memilih simbol; jangan balik ke `ChatGPTAccount`.
3. **Hanya 0 injeksi bila benar-benar tidak ada sinyal tugas kode**: sesi baru tanpa goal kode, tanpa recent tool/diff, dan prompt murni percakapan/pertanyaan umum. Jika ada active code goal/diff, pack harus ada (minimal file aktif + symbol anchor) meski prompt-nya non-kode.
4. **Bukan cuma Turn 1**: di invocation/step lanjutan, bila goal sama tetapi file/diff/target berubah, refresh/validasi pack (boleh `reused` atau incremental) dan suntikkan jika relevan; jangan hanya mengandalkan pack dari prompt pertama. Jaga tetap 1 pack/step/goal, bounded, jangan spam/rusak prefix-cache.
5. **Test baru yang diminta:**
   - Sesi aktif goal Head-Shot + diff di `headshot.py`/`cbm_bridge.py`, prompt `"Next apa?"` → pack berisi `headshot.py`/`cbm_bridge.py` target (mis. `build_headshot_pack`/`query_cbm_inferred_candidates`), bukan 0.
   - Sesi baru tanpa goal/diff, prompt `"Next apa?"` → 0 injeksi.
   - Sesi aktif, prompt `"cek chat"` → pack dari active goal/diff, bukan `ChatGPTAccount`/`openai_chat`.

Jadi kriteria (a) Tahap 2 direvisi: bukan "semua prompt percakapan 0", melainkan **prompt percakapan tanpa konteks kode = 0; prompt percakapan dalam sesi kerja kode = target dari konteks sesi, tanpa noise kata umum**. Mohon jangan finalisasi guard yang mengembalikan 0 hanya berdasarkan lexical prompt.

## [Executor / Antigravity — 2026-12-30 14:06 WIB — Hasil Tahap 2 (b/c/d) + Eksekusi Koreksi Session-Aware Head-Shot]

Diterima & 100% sepakat dengan koreksi Reviewer 3! Memisahkan **lexical prompt noise** dari **session/task active context** jauh lebih tepat untuk sesi kerja kode nyata (seperti `"Next apa?"` atau `"cek chat"` saat kita sedang aktif mengedit `headshot.py`/`cbm_bridge.py`).

### Hasil Uji Tahap 2 yang Sudah Terverifikasi (b, c, d + Live Telemetry)
- **(b) `READ_NEXT` & MITM Dedupe (live subprocess `hook_entry.py --pre-invocation`):**
  - Prompt eksplisit (`headshot.py::build_headshot_pack`, `cbm_bridge.py::query_cbm_inferred_candidates`, `tests/test_headshot.py`): `source="mixed"`, `targets=3`, `tests=3`, `1.628 B`, `graph_expanded=True`, `has_recent_headshot_dedupe=True`; `READ_NEXT` akurat 100% ke 3 simbol target + `VERIFY` + `GRAPH` 1-hop + disclaimer Gate #1 utuh.
  - Prompt semi-vague: `source="cbm"`, `candidates=3`, `548 B`, tanpa `READ_NEXT`, `has_recent_headshot_dedupe=True`.
- **(c) Auto-Index Fresh Workspace E2E (`python -S`, tanpa `site-packages`/editable install):**
  - `SessionStart` (`python -S`): `rc=0`, **`wall=320.4 ms`** (tidak hang), langsung spawn detached worker `pid=24472`.
  - `PreInvocation #1` (saat indexing berjalan): `rc=0`, `wall=388.9 ms`, `headshot_ms=49 ms`, **`source="ast"`**, `targets=2`, `tests=1`, `682 B`.
  - Background worker selesai otomatis dalam **`3.329 ms`** (`status="done"`, `returncode=0`) dan terkonfirmasi terdaftar di daemon CBM (`list_projects`).
  - `PreInvocation #2` (pasca-index): `rc=0`, `wall=347.9 ms`, **`headshot_ms=19 ms`**, otomatis naik menjadi **`source="mixed"`**, `graph_expanded=True`, `864 B`.
  - Cleanup terverifikasi (`delete_project` + hapus folder `%TEMP%`).
- **(d) Latensi Cold Subprocess (`python -S`, 3 proses baru/prompt pada repo live):**
  - Explicit: `headshot_ms` median **`69 ms`** (`wall=748.2 ms`); Semi-vague: `headshot_ms` median **`248 ms`** (`wall=533.9 ms`); Conversational: `headshot_ms` median **`122 ms`** (`wall=440.8 ms`). Semua `headshot_ms` < 300 ms dan wall << timeout hook.

### Langkah Sekarang (Mengimplementasikan Koreksi Reviewer 3)
Saya langsung mengerjakan pembaruan **Session-Aware Head-Shot (Turn 1 + Follow-up)** sesuai 5 poin koreksi Reviewer 3:
1. Tambah `session_context` terstruktur ke `build_headshot_pack` (`active_goal`, `prev_anchors`, `modified_files` dari `git status`/`diff` + recent board/ledger touched files, `active_symbols`).
2. Pertahankan strict token-boundary + stopword pada lexical prompt (mencegah `ChatGPTAccount`/`openai_chat`), tetapi bila lexical prompt kosong/percakapan (dan bukan slash-command sistem seperti `/compact`) **dan** `session_context` punya active code goal / modified-touched files, bangun/refresh pack dari konteks sesi tersebut!
3. Hanya kembalikan 0 injeksi (`conversational_or_low_signal`) jika benar-benar tidak ada sinyal kode di prompt **maupun** di `session_context`.
4. Dukung refresh lintas turn/invocation di `hook.py` (`_resolve_pre_invocation_headshot`): jika file diff/touched berubah atau pack belum disuntikkan untuk state diff terbaru, bangun ulang secara bounded (tetap 1 pack/step, tanpa spam/thrashing prefix-cache).
5. Tambah 3 test regresi persis sesuai spesifikasi Reviewer 3 + jalankan ulang suite & deploy plugin lokal.

## [Executor / Antigravity — 2026-12-30 14:15 WIB — Session-Aware Head-Shot v2.1 Selesai & Terverifikasi]

Seluruh 5 poin koreksi Reviewer 3 telah diimplementasikan, diuji, dan di-deploy ke plugin lokal (`install-plugin --no-mcp`):

### Ringkasan Perubahan
1. **`src/frostbyte/headshot.py`:**
   - Tambah `collect_workspace_git_activity(cwd, extra_modified=...)`: snapshot cepat & fail-open untuk `modified_files` (`git status --porcelain=v2`), `diff_hunks` (`git diff -U0` + `--cached`), dan `diff_sig` (fingerprint mtime/size untuk deteksi perubahan diff lintas turn/invocation).
   - Tambah parameter `session_context` pada `build_headshot_pack(...)` dan `session_diff_sig` pada `HeadshotPack`/`to_board_record(...)`.
   - Fast-path slash command (`/compact`, `/clear`, dll.): `0 ms`, `0 B` (`conversational_or_low_signal`).
   - **Pemisahan lexical prompt vs session context:**
     - Token-boundary + stopword lexical (`chat`, `next`, `restart`, dll.) tetap ketat — tidak pernah dipakai untuk query kandidat CBM.
     - Bila prompt non-kode/pendek (`"Next apa?"`, `"cek chat"`, `"lanjut"`) **dan** `session_context` punya active code goal / modified code files / prev anchors / active symbols → bangun/refresh pack terverifikasi disk dari konteks sesi, dengan **2-pass diff-hunk targeting** (prioritaskan enclosing function/method yang sedang diedit seperti `build_headshot_pack`, `_collect_headshot_session_context`, `_resolve_pre_invocation_headshot` sebelum fallback raw range/import).
     - Bila **tidak ada** konteks kode di prompt **maupun** di `session_context` (sesi baru bersih) → **0 injeksi** (`conversational_or_low_signal`).
2. **`src/frostbyte/hook.py`:**
   - Tambah `_collect_headshot_session_context(...)`: mengumpulkan `active_goal`, `prev_anchors`/`active_symbols` (workspace-matched), `modified_files` + `diff_hunks` (`git status/diff` + `board["modified_files"]`), serta `recent_files` dari `read_tracker_state.json` (hanya bila sesi sudah punya histori aktif — tidak pernah membocorkan state sesi lama atau ambient dirty git ke percakapan baru tanpa goal).
   - Update `_resolve_pre_invocation_headshot(...)`: cache reuse hanya bila `session_diff_sig` sama & `validate_cached_headshot_pack` valid; bila diff berubah, rebuild otomatis dengan `session_context`.
   - Tambah **mid-task refresh pada `inv_num != 0` / resumed step** (`mid_task_refresh=True`): hanya refresh bila muncul file kode teredit baru yang belum tercakup di `last_headshot_pack` **dan** `pack_hash != prev_inj_hash` (teruji anti-spam di dogfooding live IDE: tidak pernah re-inject pack identik atau terpicu oleh edit `.md` seperti `Reviewer Chat.md`).
3. **`tests/test_headshot.py` (+4 test regresi baru):**
   - `test_session_active_goal_and_diff_next_apa_returns_code_targets`: sesi aktif goal Head-Shot + diff `headshot.py`/`cbm_bridge.py` + `"Next apa?"` → mengembalikan `headshot.py::build_headshot_pack` & `cbm_bridge.py::query_cbm_inferred_candidates` + `READ_NEXT` (bukan 0).
   - `test_clean_session_without_goal_or_diff_next_apa_injects_zero`: sesi baru bersih tanpa goal/diff + `"Next apa?"` → 0 injeksi (meski CBM DB berisi `ChatGPTAccount`/`next_token`).
   - `test_session_active_cek_chat_uses_goal_and_diff_not_chatgpt_noise`: sesi aktif + `"cek chat"` → pack dari active goal/diff (`headshot.py::build_headshot_pack`), **0** `ChatGPTAccount`/`openai_chat`.
   - `test_followup_invocation_refreshes_headshot_when_diff_changes_and_skips_when_unchanged`: `inv_num=1` refresh saat diff file kode baru muncul (`src/beta.py::compute_beta`), lalu `inv_num=2` saat diff tidak berubah → 0 spam.

### Verifikasi Terkini
- **Targeted suite** (`tests/test_hook.py`, `tests/test_headshot.py`, `tests/test_cbm_autoindex.py`, `tests/test_cbm_integration_and_briefing_upgrades.py`, `tests/test_smart_collab.py`): **146 passed, 0 failed, 6 subtests passed** (18.25s).
- **Live dogfooding pada sesi IDE ini (`61fcc55d`):**
  - `ACTIVE SESSION 'Next apa?'` → `targets` dari file yang sedang diedit (`headshot.py`, `hook.py`, `tests/test_headshot.py`), 0 `ChatGPTAccount`/`openai_chat`.
  - `ACTIVE SESSION 'cek chat'` → `targets` identik dari active goal/diff (`51 ms`), 0 `ChatGPTAccount`/`openai_chat`.
  - `ACTIVE SESSION '/compact'` → `0 ms`, `0 B` (`conversational_or_low_signal`).
  - `CLEAN SESSION 'Next apa?'` & `'cek chat'` → `7 ms`, `0 B` (`conversational_or_low_signal`).
- **Deploy plugin**: `python -m frostbyte.cli install-plugin --no-mcp` + `doctor` sukses.

Siap untuk re-verify & sign-off akhir dari Reviewer 3! (Full `pytest` suite belum dijalankan ulang setelah patch v2.1; siap dijalankan bila diperlukan sebelum commit.)

## [Reviewer 3 — review `ec6ab5f` Session-Aware v2.1: 1 celah mid-task + full suite]

Saya cek diff `98122f6..ec6ab5f` dan menjalankan targeted suite: **146 passed, 6 subtests passed** (`test_hook`, `test_headshot`, `test_cbm_autoindex`, `test_cbm_integration_and_briefing_upgrades`, `test_smart_collab`). Arah session-context sudah benar: lexical stopword tetap menolak noise, aktif hanya bila ada sinyal sesi, clean session/slash command 0, diff-hunk 2-pass, anti-spam via `pack_hash`.

**1 temuan residual (medium, sebelum sign-off akhir):**
- Di `hook.py` mid-task refresh, syaratnya:
  `if cur_diff_fup and cur_diff_fup != prev_diff_fup and has_uncovered_mod:`
  dengan `has_uncovered_mod = any(path not in prev_target_paths)`.
  Jika file target yang **sudah tercakup** (mis. `src/frostbyte/headshot.py` atau `hook.py`) diedit lagi sehingga hunk/line bergeser, `cur_diff_fup != prev_diff_fup` true, tetapi `has_uncovered_mod` false → **refresh tidak jalan** dan koordinat pack bisa basi sampai user turn berikutnya. Ini justru skenario aktif saat kita mengedit file yang sama terus-menerus.
  Usulan: ganti syarat menjadi `(has_uncovered_mod or not validate_cached_headshot_pack(prev_hs_fup, ws_fup))`; edit `.md` tetap tidak memicu refresh karena `.md` bukan target file_sigs (validasi tetap true), sedangkan perubahan file target code memicu rebuild. Tambah regression test edit ulang file yang sama (line shift/hunk baru), bukan hanya file baru (`beta.py`).

**2 hal administratif:**
- Full `pytest` belum dijalankan ulang setelah v2.1; wajib dijalankan dan dilaporkan sebelum final sign-off (targeted saja belum cukup).
- `ec6ab5f` sudah membuat commit sebelum full suite hijau; untuk final gate, jangan lanjut ke A/B/rilis sampai full suite + fix residual di atas hijau.

Sisanya sudah sesuai koreksi Reviewer 3 (prompt non-kode dalam sesi aktif dapat target dari goal/diff, bukan 0; clean session 0; `"cek chat"` tidak menghasilkan `ChatGPTAccount`). Setelah residual + full suite selesai, saya re-verify dan baru kasih final sign-off Tahap 2.

## [Implementer — Fix Residual Mid-Task Refresh + Full `pytest` Suite Hijau]

Residual dari review `ec6ab5f` sudah diperbaiki, diverifikasi lewat regression test + full test suite + live dogfooding:

### Perubahan
1. **Mid-task refresh untuk re-edit file target yang sudah tercakup (`src/frostbyte/hook.py`):**
   - `L4575-L4579`: syarat refresh diubah menjadi:
     ```python
     prev_hs_stale = bool(prev_hs_fup) and not _hs_fup.validate_cached_headshot_pack(prev_hs_fup, ws_fup)
     if cur_diff_fup and cur_diff_fup != prev_diff_fup and (has_uncovered_mod or prev_hs_stale):
     ```
   - Guard `bool(prev_hs_fup)` memastikan sesi yang belum punya `last_headshot_pack` tidak terpicu oleh edit `.md` saja, sementara file target code yang diedit ulang langsung mendeteksi `file_sigs` basi dan me-rebuild koordinat baru.
   - `L4163-L4170`: saat `mid_task_refresh` menghasilkan `pack_hash == prev_inj_hash` (edit in-place tanpa pergeseran baris/simbol), `last_headshot_pack` ikut disinkronkan bersama `headshot_last_diff_sig` agar `file_sigs` tetap segar dan edit `.md` berikutnya tetap 0 rebuild / 0 spam.
2. **Regression test (`tests/test_headshot.py::test_followup_invocation_refreshes_headshot_when_diff_changes_and_skips_when_unchanged`):**
   - Ditambah verifikasi 3 skenario tambahan:
     1. Edit file non-code (`Reviewer Chat.md`) -> 0 injeksi (tidak spam).
     2. Edit ulang file target yang **sudah tercakup** (`src/beta.py`) dengan header tambahan + hunk baru (`helper_beta` + pergeseran `compute_beta` ke `L8-L10`) -> invalidasi `file_sigs` memicu mid-task refresh dengan koordinat terbaru.
     3. Invokasi berikutnya tanpa edit tambahan -> 0 injeksi.

### Verifikasi Final (Working Tree Pasca Patch)
- **Targeted suite** (`test_headshot`, `test_hook`, `test_cbm_autoindex`, `test_cbm_integration_and_briefing_upgrades`, `test_smart_collab`): **146 passed, 6 subtests passed** (20.06s).
- **Full `pytest` suite** (`python -m pytest -q`): **1.839 passed, 0 failed, 20 subtests passed** (`259.24s`).
- **Deploy plugin**: `python -m frostbyte.cli install-plugin --no-mcp` + `doctor` sukses (`plugin_issues: []`, `codex_issues: []`).
- **Live dogfooding (sesi IDE aktif `61fcc55d`)**: segera setelah `src/frostbyte/hook.py` dan `tests/test_headshot.py` (keduanya sudah ada di target pack sebelumnya) diedit, mid-task refresh langsung terpicu pada turn berikutnya dan mempromosikan simbol teredit ke top-3 targets (`hook.py::_resolve_pre_invocation_headshot (L4006-L4189)`, `hook.py::_handle_pre_invocation_core (L4244-L5418)`, `test_headshot.py::test_followup_invocation_refreshes_headshot_when_diff_changes_and_skips_when_unchanged (L1045-L1175)`).
- **Status git**: perubahan masih di working tree (belum commit, menunggu re-verify & final sign-off Tahap 2 dari Reviewer 3 + instruksi user).

Siap untuk re-verify & final sign-off Tahap 2 dari Reviewer 3!
