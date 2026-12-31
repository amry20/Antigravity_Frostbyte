Berikut penjelasan teknis berdasarkan implementasi aktual di repositori ini:

---

### 1. Pemilihan Batas Pemotongan History yang Valid (Pasangan Tool Call & `keep_recent_turns`)

Penentuan batas pemotongan utama dilakukan oleh [`_find_compaction_target`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L283-L330) dengan bantuan pengecekan keseimbangan tool call dan kelengkapan giliran (turn):

1. **Verifikasi pasangan `functionCall` / `functionResponse` dalam O(N)**
   - [`_compute_prefix_call_balance`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L159-L243) (dipanggil otomatis oleh `_find_compaction_target` saat `n >= 12` jika belum dihitung, atau di [`mitm_summarizer.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2765-L2775)) memindai `contents` sekali jalan dan menghasilkan:
     - `prefix_balanced[idx]`: bernilai `True` iff `contents[:idx]` valid secara struktur dan setiap `functionCall` berpasangan dengan `functionResponse` berikutnya (mencocokkan `name`, serta `response["id"] == call_id` bila `response["id"]` bertipe `str`), sehingga daftar `strict_pending` kosong tepat di indeks `idx`.
     - `prefix_ancient_max_pos[idx]`, `max_unmatched_fc_pos`, dan `max_orphan_fr_pos` untuk mendeteksi apakah ketidakseimbangan hanya berasal dari tool call lama yang yatim/dibatalkan.
   - Jika `prefix_balanced` tidak diberikan (`n < 12`), [`_is_complete_boundary_at`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L246-L273) memanggil [`_all_tool_calls_balanced(contents[:idx])`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L122-L156).

2. **Syarat titik potong lengkap ([`_is_complete_boundary_at`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L246-L273))**
   Sebuah indeks `idx` (`2 <= idx < len(contents)`) hanya sah menjadi batas compaction jika:
   - `contents[idx]` lolos [`is_fresh_user_text_turn`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L92-L109): `role == "user"`, `parts` non-kosong tanpa `functionCall` maupun `functionResponse`, dan memiliki teks non-`thought` yang tidak kosong serta bukan sekadar blok injeksi harness Codex ([`_is_codex_harness_injection`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L85-L89)).
   - `contents[idx - 1]` memiliki `role == "model"`, memiliki minimal satu `part` teks non-`thought` yang tidak kosong, dan **tidak** mengandung `functionCall` atau `functionResponse`.
   - Seluruh tool call pada prefix `contents[:idx]` seimbang (`prefix_balanced[idx]` atau `_all_tool_calls_balanced(contents[:idx])`).

3. **Penerapan `keep_recent_turns` di [`_find_compaction_target`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L283-L330)**
   - Jika `len(contents) < 3`, mengembalikan `0`.
   - **Penentuan jangkar akhir (`start_idx`)**:
     - Jika `_is_complete_boundary_at(contents, n - 1, prefix_balanced)` benar: bila `keep == 0`, langsung kembalikan `n - 1`; bila `keep > 0`, mulai pencarian mundur dari `start_idx = n - 2`.
     - Jika tidak, tetapi `is_fresh_user_text_turn(contents[-1])` benar (misalnya ada beberapa pesan `user` berturut-turut di akhir seperti prompt user + `<SYSTEM_MESSAGE>`): fungsi berjalan mundur dari `n - 2` selama masih `is_fresh_user_text_turn` untuk mencari `anchor` pertama yang memenuhi `_is_complete_boundary_at`. Jika `anchor == 0`, kembalikan `0`; jika `keep == 0`, kembalikan `anchor`; selain itu `start_idx = anchor - 1`.
     - Jika kondisi di atas tidak terpenuhi, kembalikan `0`.
   - **Pemilihan batas mundur**: berjalan mundur dari `start_idx` ke `1`, mengumpulkan setiap indeks yang lolos `_is_complete_boundary_at` ke list `valid`. Begitu `len(valid) >= keep`, fungsi mengembalikan `valid[-1]` (menyisakan tepat `keep` turn tanya-jawab user terbaru secara verbatim di tail). Jika jumlah batas valid lebih sedikit dari `keep`, mengembalikan `valid[-1]` (atau `0` jika kosong).

4. **Fallback pemotongan di [`mitm_summarizer.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2770-L2998)**
   Jika `_find_compaction_target` mengembalikan `0` atau tidak lolos `_compact_gate` / batas `runaway_chars`, `mitm_summarizer.py` menerapkan beberapa fallback bertahap (tetap menjaga pasangan tool call):
   - Mencari kandidat batas lengkap dalam jendela mundur (`valid_boundaries`, L2802-2821).
   - **Mid-turn split (`_is_mid_split`, L2836-2874)**: memotong pada pesan `model` (tanpa `functionResponse`) tepat setelah pesan `user` atau `functionResponse`, dengan syarat `prefix_balanced[idx] == True` (menghasilkan pair `single_user_message=True` karena tail dimulai dengan `model`).
   - **Ancient-unbalanced fallback (`_prefix_only_ancient_unbalanced`, L2886-2956)**: mengizinkan pemotongan bila ketidakseimbangan hanya berasal dari `functionCall` sangat lama (`0 <= prefix_ancient_max_pos[idx] <= idx - 5`, `idx > max_unmatched_fc_pos`, `idx > max_orphan_fr_pos`) **dan** tail yang dipertahankan tetap seimbang penuh (`_all_tool_calls_balanced(contents[idx:])`).
   - **Verify-triggered fallback** (L2957-2982) dan **speculative boundary snapping** (L2986-2997).
   - *(Untuk compaction intra-turn pada `parts` tunggal, [`_find_safe_parts_compact_cutoff`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L1835-L1872) memakai `open_ids`/`open_anon` agar `cut` seimbang dan `parts[cut]` bukan `functionResponse`.)*

---

### 2. Perhitungan Kunci Cache Epoch & Field yang Sengaja Dikecualikan

1. **Cara perhitungan kunci cache**
   - Fungsi utama: [`_epoch_cache_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L333-L346):
     ```python
     payload = _dumps([format_version, model, raw_prefix_hash])
     return hashlib.sha256(payload.encode("utf-8")).hexdigest()
     ```
   - Komponennya:
     - `format_version`: default [`COMPACT_FORMAT_VERSION`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L35) (`"v2.1"`).
     - `model`: nama/tag model.
     - `raw_prefix_hash`: nilai `hashes[target - 1]` dari [`prefix_hashes(contents)`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L292-L302), yaitu chain hash SHA-256 berurutan atas serialisasi `_dumps(msg)` + `b"\x00"` untuk `messages[0..target-1]`.
   - Kompatibilitas mundur saat lookup: [`_find_best_compact_epoch`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2535-L2555) juga mencocokkan kunci lama via [`_legacy_epoch_cache_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L349-L356) (yang dahulu memasukkan `context_config_hash`), namun penulisan cache baru (`compact_store.put` di [`mitm_summarizer.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L3052-L3060)) selalu memakai `_epoch_cache_key`.

2. **Field yang sengaja dikecualikan dan alasannya**
   - **`context_config_hash`** (fingerprint atas [`_CONTEXT_CONFIG_KEYS`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/usage_collector.py#L10): `systemInstruction`, `tools`, `toolConfig`): parameter ini tetap diterima oleh `_epoch_cache_key` demi kompatibilitas signature pemanggil, tetapi **sengaja tidak dimasukkan** ke payload hash. Alasannya (sesuai docstring `_epoch_cache_key`): agar drift atau osilasi pada `systemInstruction` maupun `tools` tidak membatalkan epoch yang sudah dikompaksi (invalidate) dan tidak menyebabkan lookup mundur (regresi) ke batas epoch yang lebih tua.
   - **`generationConfig`**: **sengaja dikecualikan** bahkan dari [`hash_context_config`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/usage_collector.py#L36-L42) itu sendiri. Alasannya: batas thinking/output pada `generationConfig` berubah-ubah per turn dan tidak boleh membatalkan kunci compact-epoch (yang akan memicu re-compaction berulang dan merusak prompt cache).

---

### 3. Kapan dan Apa yang Dilakukan Konsolidasi State Multi-Epoch

1. **Kapan konsolidasi dipicu**
   - Kedalaman rantai epoch dihitung oleh [`extract_compact_chain_depth`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L483-L497) (membaca `chain_depth=(\d+)` dari header, atau menghitung `1 + jumlah "## Prior Epoch State" + jumlah "## Consolidated Epoch Archive"`).
   - Konsolidasi dijalankan ketika terdapat `prior_summary` (`prior_clean`) **dan** `eff_depth > 3` (artinya rantai compaction sudah melewati 3 epoch) pada dua jalur:
     - [`build_compaction_pair`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L1496-L1505): memanggil `consolidate_prior_epoch_state(prior_clean, budget=max(256, int(rem * 0.32)), chain_depth=eff_depth)` dan menaruh hasilnya di seksi `## Consolidated Epoch Archive (epochs 1..{eff_depth - 1})` (sementara `eff_depth <= 3` langsung menaruh `prior_clean` ke `## Prior Epoch State` dengan porsi 35%).
     - [`build_llm_compaction_prompt`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L1686-L1690): memanggil `consolidate_prior_epoch_state(prior_clean, budget=max(1_200, int(budget * 0.45)), chain_depth=eff_depth)` sebelum menyusun prompt ringkasan LLM.

2. **Apa yang dilakukan [`consolidate_prior_epoch_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L511-L677)**
   - Jika `prior_clean` kosong atau `budget <= 128`, langsung mengembalikan `prior_clean`.
   - Memilah baris `prior_clean` (melewati baris header `[FROSTBYTE_AUTO_COMPACT...` dan boilerplate pembuka) ke bucket berdasarkan heading `## ...`: `goals`, `ideas`, `constraints`, `files`, `decisions`, `open`, `commands`, dan `misc`.
   - Menjaga integritas tag & deduplikasi file:
     - Bullet keputusan bertag `[IMPLEMENTED]` atau `[PROPOSED` dicegah masuk ke bucket file meski menyebut path (`[PROPOSED` masuk `open_tasks`, `[open:` masuk `ideas`, `[IMPLEMENTED]`/`root cause` masuk `decisions`).
     - Entri file (di bucket `files` atau baris dengan `sha256:`, `syms=[`, `read_syms=[`, `- Read files:`) dideduplikasi berdasarkan path ter-normalisasi ([`_norm_dedup_path`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L25)): mempertahankan baris terbaru (sehingga `sha256` terbaru terjaga) dan menggabungkan daftar simbol dari `read_syms=[...]` / `syms=[...]` ke `rec["syms"]`.
   - Membangun output terkonsolidasi diawali `"Consolidated across {max(1, chain_depth - 1)} prior epochs (intermediate trial-and-error logs pruned):"` dengan aturan retensi:
     - **`### Prior Ideas (protected)`** & **`### Prior Constraints (protected)`**: seluruh ide dan larangan yang terproteksi dipertahankan.
     - **Goals**: jika lebih dari 3, hanya mempertahankan goal awal (root) dan 2 goal terakhir (`[goals[0], *goals[-2:]]`), dideduplikasi.
     - **`### Prior Files`**: maksimal 18 entri terakhir (`[-18:]`), dengan `syms=[...]` digabung hingga 12 simbol pertama (`rec["syms"][:12]`).
     - **`### Prior Decisions`**: maksimal 10 keputusan terakhir (`[-10:]`).
     - **Commands**: memangkas log trial-and-error lama, hanya menyisakan maksimal 4 entri terakhir (`commands[-4:]`).
     - **`### Prior Open & Proposed Tasks ...`**: maksimal 8 item terakhir (`open_tasks[-8:]`).
     - **`misc_lines[-8:]`**: hanya disertakan sebagai fallback jika output lain hampir kosong (`len(out_lines) <= 2`).
   - Terakhir, baris-baris dipadatkan secara berurutan agar tidak melebihi `budget` karakter (fallback `prior_clean[:budget]` jika baris pertama saja melampaui budget).

---

### 4. Syarat Tail Percakapan Dideteksi Berakhir dengan Verifikasi Uji/Build Sukses

Deteksi dilakukan oleh [`detect_verified_success_in_tail`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L680-L773) (dan digating oleh pemanggil di [`mitm_summarizer.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2728-L2751)):

1. **Syarat di dalam [`detect_verified_success_in_tail`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L680-L773)**
   - **Panjang minimum tail**: `len(contents) - start_idx >= 6`.
   - **Pelacakan panggilan & write**: selama iterasi `idx` dari `start_idx` ke `n - 1`:
     - Menghitung `prior_writes` untuk `functionCall` yang masuk `_WRITE_TOOL_NAMES` ([`WRITE_TOOLS`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tool_policy.py#L11)).
     - Mencatat pemanggilan command dari [`EAGER_RESPONSE_TOOLS`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tool_policy.py#L31) (`run_command`, `exec_command`, `shell_command`) atau `fb_execute` / `ctx_execute`, lalu menandai `is_verify_cmd = True` bila argumen perintah (`CommandLine`/`command`/`cmd`/`script`/`code`) cocok dengan [`_VERIFY_CMD_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L386-L396) (`pytest`, `unittest`, `cargo test/check/build`, `go test/build/vet`, `npm`/`yarn`/`pnpm` test/build, `vitest`, `jest`, `cmake`/`ninja`/`make`, `mvn`/`gradle`, `dotnet`, `mypy`, `pyright`, `ruff check`, `flake8`, `eslint`, `tsc`, dll.).
   - **Kriteria pass vs fail pada `functionResponse`** (untuk eager-response tools, `call_mcp_tool`, `fb_execute`, `ctx_execute`, mengambil hingga `4_000` karakter via `_extract_response_text`):
     - **Gagal** jika cocok [`_VERIFY_FAIL_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L407-L414) (exit/returncode `>= 1`, `\d+ failed/errors`, `FAILED`, `Traceback`, `AssertionError`, `fatal error:`): menaikkan `prior_failures += 1`, dan jika sudah ada `latest_pass` sebelumnya, menandai `has_failure_after_pass = True`.
     - **Lulus (`latest_pass`)** jika tidak cocok `_VERIFY_FAIL_RE` dan memenuhi salah satu:
       1. `is_verify_cmd` benar **dan** output cocok [`_VERIFY_EXIT0_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L397-L402) (exit/returncode `0`), **atau**
       2. Output cocok [`_VERIFY_PASS_METRICS_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L403-L406) (`\d+ passed`, `Ran N tests in ... OK`, `test result: ok`, `Project build complete`, `All tests passed`) **dan** (`has_exit0` atau tidak mengandung [`_ERROR_SIGNAL_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L64-L66)).
       Setiap pass baru mereset `has_failure_after_pass = False`.
   - **Syarat validasi akhir agar tidak mengembalikan `None`** (L765-773):
     1. Ada `latest_pass` dan `has_failure_after_pass == False` (tidak ada kegagalan setelah pass terakhir).
     2. Pass terjadi di ujung percakapan: `latest_pass["resp_idx"] >= n - 6` (dalam 6 pesan terakhir).
     3. Ada konteks pendahulu sebelum perintah pass: `latest_pass["call_idx"] > start_idx + 2`.
     4. Didahului bukti siklus debugging/edit: `prior_failures >= 1` **atau** `prior_writes >= 2`.

2. **Syarat tambahan di pemanggil ([`mitm_summarizer.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2728-L2751))**
   Sebelum memicu *verify-compact*:
   - `verify_compact` aktif dan tidak dalam periode cooldown (`eff_now - best_created_at >= verify_compact_cooldown_sec` bila ada epoch `best`).
   - Jumlah pesan setelah epoch sebelumnya memenuhi `n - prev_k >= min_verify_msgs + kept_guard` (`min_verify_msgs = max(6, verify_compact_min_messages)`, `kept_guard = max(4, min(compact_keep_recent_turns, 12))` bila ada `best`, else `0`).
   - `tail_total_chars >= max(min_meaningful_delta, int(verify_compact_min_chars))`.
   - Jika ada `best`, jarak `verify_info["call_idx"] - prev_k >= min_verify_msgs`.