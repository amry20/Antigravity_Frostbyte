Berikut adalah penjelasan teknis mekanisme epoch compaction berdasarkan implementasi aktual di repositori ini.

---

### 1. Pemilihan Batas Pemotongan History terhadap Pasangan Tool Call dan `keep_recent_turns`

Logika penentuan batas berada di [src/frostbyte/epoch_compactor.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L92-L330), dengan fallback lanjutan di [`_apply_epoch_compaction`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2764-L2930).

#### A. Validitas Pasangan Tool Call (`_compute_prefix_call_balance` & `_all_tool_calls_balanced`)
* [`_compute_prefix_call_balance`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L159-L243) melakukan satu kali pemindaian $O(N)$ pada `contents` dan menghasilkan `(prefix_balanced, prefix_ancient_max_pos, max_unmatched_fc_pos, max_orphan_fr_pos)`.
* Untuk jalur strict (`prefix_balanced[idx]`, ekuivalen dengan [`_all_tool_calls_balanced(contents[:idx])`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L122-L156)):
  * Setiap pesan dan `parts` harus bertipe `dict` / `list` of `dict`.
  * Setiap `functionCall` menambahkan tuple `(call_id, name)` ke antrean `strict_pending`.
  * Setiap `functionResponse` mencocokkan elemen pertama di `strict_pending` yang memiliki `name == response["name"]` dan (jika `response.get("id")` bertipe `str`) `response_id == call_id`. Jika tidak cocok, `strict_valid` menjadi `False`.
  * `prefix_balanced[idx]` bernilai `True` hanya bila `strict_valid` tetap `True` dan `strict_pending` kosong hingga indeks `idx - 1`.

#### B. Syarat Titik Batas Lengkap (`_is_complete_boundary_at`)
Fungsi [`_is_complete_boundary_at`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L246-L273) (serta pembungkus [`is_complete_compaction_boundary`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L276-L280) untuk ujung `contents`) menyatakan indeks `idx` sebagai batas pemotongan yang valid hanya jika:
1. `2 <= idx < len(contents)` dan `contents[idx]` lolos [`is_fresh_user_text_turn`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L92-L109): `role == "user"`, tidak memiliki `functionCall` maupun `functionResponse`, serta memiliki minimal satu part teks non-`thought` yang bukan sekadar blok wrapper harness Codex (`_is_codex_harness_injection`).
2. `contents[idx - 1]` adalah pesan `role == "model"` yang sudah selesai: memiliki minimal satu part teks non-`thought` yang tidak kosong, dan **tidak** mengandung `functionCall` maupun `functionResponse`.
3. `prefix_balanced[idx]` (atau `_all_tool_calls_balanced(contents[:idx])`) bernilai `True`.

#### C. Pemilihan Batas terhadap `keep_recent_turns` (`_find_compaction_target`)
Fungsi [`_find_compaction_target`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L283-L330) (default `DEFAULT_COMPACT_KEEP_RECENT_TURNS = 8` dari [src/frostbyte/tail_condenser.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L39)):
1. Jika `len(contents) < 3`, mengembalikan `0`. Jika `prefix_balanced` belum diberikan dan `len(contents) >= 12`, menghitung `_compute_prefix_call_balance(contents)`.
2. Menentukan titik awal pemindaian mundur (`start_idx`):
   * Jika `contents[-1]` sudah merupakan batas lengkap (`_is_complete_boundary_at(contents, n - 1, prefix_balanced)`): jika `keep == 0`, langsung mengembalikan `n - 1`; jika `keep > 0`, `start_idx = n - 2`.
   * Jika `contents[-1]` adalah `is_fresh_user_text_turn` tetapi bukan batas lengkap (misalnya ada beberapa pesan user beruntun seperti injeksi `<SYSTEM_MESSAGE>` di akhir), loop berjalan mundur selama pesan masih `is_fresh_user_text_turn` untuk mencari `anchor` pertama yang lolos `_is_complete_boundary_at`. Jika `keep == 0`, mengembalikan `anchor`; selain itu `start_idx = anchor - 1`.
   * Selain dua kondisi di atas, mengembalikan `0`.
3. Dari `start_idx` mundur hingga `1`, setiap indeks yang lolos `_is_complete_boundary_at` ditambahkan ke daftar `valid`. Saat `len(valid) >= keep`, fungsi mengembalikan `valid[-1]` sehingga tepat `keep` turn Q&A user lengkap terbaru tetap dipertahankan verbatim di tail. Jika jumlah batas valid lebih sedikit dari `keep`, mengembalikan batas tertua yang ditemukan (`valid[-1]`) atau `0`.

#### D. Fallback di `mitm_summarizer.py`
Dalam [`_apply_epoch_compaction`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2786-L2930), jika `_find_compaction_target` menghasilkan `0` (atau gagal lolos `_compact_gate`):
* Untuk turn panjang/runaway (`active_len >= 12`, `tail_total_chars >= runaway_chars`, `compact_keep_recent_turns == 0` saat sudah ada epoch, atau `trailing_fresh_user and prefix_balanced[n - 1]`), pencari mencoba kandidat `valid_boundaries` di atas `prev_k`.
* Jika tetap `0`, dipakai **mid-split** ([`_is_mid_split`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2836-L2874)): memotong tepat sebelum pesan `model` (tanpa `functionResponse`) yang mengikuti pesan `user` atau `functionResponse`, dengan syarat `prefix_balanced[idx]` bernilai `True` dan menyisakan `eff_keep_tail` (atau minimal `4` pesan saat runaway).
* Jika masih `0`, dipakai [`_prefix_only_ancient_unbalanced`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2886-L2923): membolehkan batas lengkap di atas `prev_k + 3` meskipun ada `functionCall` tak berpasangan di masa lalu asalkan letaknya kuno (`0 <= prefix_ancient_max_pos[idx] <= idx - 5`), `idx > max_unmatched_fc_pos`, `idx > max_orphan_fr_pos`, dan seluruh tail yang dipertahankan seimbang (`_all_tool_calls_balanced(contents[idx:])`).

---

### 2. Perhitungan Kunci Cache Epoch & Field yang Sengaja Dikecualikan

Kunci cache dihitung oleh [`_epoch_cache_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L333-L346):
```python
payload = _dumps([format_version, model, raw_prefix_hash])
return hashlib.sha256(payload.encode("utf-8")).hexdigest()
```
Komponen pembentuknya:
* `format_version`: default `COMPACT_FORMAT_VERSION` (`"v2.1"` di [src/frostbyte/tail_condenser.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L35)).
* `model`: nama model (untuk mode intra-message dipakai `model_tag = f"{model}:intra:{len(contents)}"` di [`mitm_summarizer.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2414)).
* `raw_prefix_hash`: elemen `hashes[k - 1]` dari [`prefix_hashes`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L292-L302), yakni rantai SHA-256 inkremental dari serialisasi `_dumps(msg)` + `b"\x00"` untuk `contents[0..k-1]` (atau `prefix_hashes(parts, seed=f"parts_compact:{len(contents)}:{head0_sig}:")` pada intra-message compaction).

**Field yang sengaja dikecualikan dan alasannya:**
1. **`context_config_hash`** (berisi hash `systemInstruction`, `tools`, dan `toolConfig` dari [`hash_context_config`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/usage_collector.py#L10-L42)): parameter ini tetap diterima oleh `_epoch_cache_key` demi kompatibilitas pemanggil, namun **sengaja dikeluarkan dari payload SHA-256**. Alasannya, perubahan kecil atau osilasi pada `systemInstruction` / `tools` tidak boleh membatalkan epoch yang sudah ter-cache atau meregresikan pencarian ke batas epoch yang lebih lama. Untuk kompatibilitas mundur terhadap entri cache lama, [`_find_best_compact_epoch`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2535-L2555) juga mengecek [`_legacy_epoch_cache_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L349-L356) yang masih menyertakan `context_config_hash` di list `[format_version, model, context_config_hash, raw_prefix_hash]`.
2. **`generationConfig`**: di hulu, [`hash_context_config`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/usage_collector.py#L36-L42) juga sengaja mengecualikan `generationConfig` (karena batas thinking/output berubah-ubah antar-turn) agar tidak memicu re-compaction dan cache bust.

---

### 3. Konsolidasi State Multi-Epoch

#### A. Kapan Dipicu
Konsolidasi dijalankan di dua tempat di [src/frostbyte/epoch_compactor.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py):
* [`build_compaction_pair`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L1422-L1506) (mode deterministik, dengan `budget=max(256, int(rem * 0.32))`, menghasilkan section `## Consolidated Epoch Archive (epochs 1..{eff_depth - 1})`).
* [`build_llm_compaction_prompt`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L1684-L1701) (mode LLM, dengan `budget=max(1_200, int(budget * 0.45))`, menghasilkan blok `### Prior State Handoff (Consolidated Epochs 1..{eff_depth - 1})`).

Syarat pemicu: ada `prior_summary` non-kosong **dan `eff_depth > 3`**. Nilai `eff_depth` diambil dari argumen `chain_depth`, atau jika `None` dihitung dari [`extract_compact_chain_depth`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L483-L497)`(prior_clean) + 1` (membaca `chain_depth=<N>` via `_CHAIN_DEPTH_RE`, atau menghitung jumlah header `"## Prior Epoch State"` + `"## Consolidated Epoch Archive"` + `1`). Jika `eff_depth <= 3`, `prior_clean` dipakai langsung tanpa konsolidasi.

#### B. Apa yang Dilakukan (`consolidate_prior_epoch_state`)
Fungsi [`consolidate_prior_epoch_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L511-L677) (langsung mengembalikan `prior_clean` jika kosong atau `budget <= 128`):
1. Mem-parse baris `prior_clean`, membuang header `[FROSTBYTE_AUTO_COMPACT...]` dan boilerplate pembuka, lalu mengelompokkan baris berdasarkan heading `## ...` ke bucket `goals`, `ideas`, `constraints`, `files`, `decisions`, `open`, `commands`, dan `misc`.
2. **Deduplikasi file & penggabungan simbol**: baris file (bucket `files` atau mengandung `sha256:`, `syms=[`, `read_syms=[`, `- Read files:`) yang tidak bertag `[IMPLEMENTED]`/`[PROPOSED` dideduplikasi per path ternormalisasi (`_norm_dedup_path`), mempertahankan baris terbaru (termasuk `sha256` terbaru) dan menggabungkan semua simbol `read_syms`/`syms` unik. Saat output dibangun, hanya menyimpan maksimal **18 entri file terakhir** (`[-18:]`) dengan hingga **12 simbol** pertama pada `syms=[...]`.
3. **Perlindungan status keputusan/ide**: item bertag `[IMPLEMENTED]` atau `[PROPOSED` di bucket `files`/`misc` dicegah masuk ke `file_entries` (`[PROPOSED` diarahkan ke `open_tasks`, lainnya ke `decisions`); item `[open:` di `decisions` diarahkan ke `ideas`.
4. **Retensi terstruktur & pemangkasan log**:
   * `ideas` (`### Prior Ideas (protected)`) dan `constraints` (`### Prior Constraints (protected)`) dipertahankan penuh.
   * `goals`: jika lebih dari 3, hanya menyimpan goal awal (`goals[0]`) dan 2 goal terakhir (`goals[-2:]`).
   * `decisions`: dibatasi maksimal **10 terakhir** (`decisions[-10:]`).
   * `commands`: dibatasi maksimal **4 terakhir** (`commands[-4:]`) untuk memangkas log trial-and-error antar-epoch yang sudah usang.
   * `open_tasks`: dibatasi maksimal **8 terakhir** (`open_tasks[-8:]`) di bawah `### Prior Open & Proposed Tasks ...`.
   * Jika baris yang terkumpul terlalu sedikit (`len(out_lines) <= 2`), fallback menyertakan maksimal 8 `misc_lines` terakhir.
5. **Pemotongan terhadap `budget`**: menyusun baris secara berurutan selama `used + add <= budget`; jika tidak ada yang muat, fallback ke `prior_clean[:budget]`.

---

### 4. Syarat Tail Percakapan Dideteksi Berakhir dengan Verifikasi Uji/Build Sukses

Deteksi dilakukan oleh [`detect_verified_success_in_tail`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L680-L773) dan dipicu oleh [`_apply_epoch_compaction`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2725-L2751).

#### A. Syarat di dalam `detect_verified_success_in_tail(contents, *, start_idx=0)`
1. **Panjang minimum segmen tail**: `len(contents) - start_idx >= 6`.
2. **Pelacakan write & eksekusi perintah pada `contents[start_idx:]`**:
   * Setiap `functionCall` di-resolve via `_resolve_mcp_tool(name, args)`:
     * Jika `eff_name in _WRITE_TOOL_NAMES`, `prior_writes` bertambah 1.
     * Jika `name in _EAGER_RESPONSE_TOOL_NAMES` atau `eff_name in {"fb_execute", "ctx_execute"}`, argumen perintah (`CommandLine`, `command`, `cmd`, `script`, `code`) dicocokkan terhadap [`_VERIFY_CMD_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L386-L396) (mis. `pytest`, `unittest`, `cargo test/check/build`, `go test/build/vet`, `npm/yarn/pnpm test/build/...`, `vitest`, `jest`, `cmake --build`, `make`, `idf.py build`, `mvn`, `gradle`, `dotnet`, `mypy`, `pyright`, `ruff check`, `eslint`, `tsc`) untuk menandai `is_verify_cmd`.
   * Setiap `functionResponse` untuk `_EAGER_RESPONSE_TOOL_NAMES`, `call_mcp_tool`, `fb_execute`, atau `ctx_execute` dipasangkan kembali ke pemanggilnya (via `call_id` atau antrean FIFO), lalu respons teksnya diambil hingga 4.000 karakter.
3. **Evaluasi Pass vs Fail**:
   * Jika respons cocok [`_VERIFY_FAIL_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L407-L414) (exit code non-zero, `failed`/`errors`, `FAILED`, `Traceback`, `AssertionError`, `fatal error:`): `prior_failures += 1` dan (bila sudah ada `latest_pass` sebelumnya) `has_failure_after_pass = True`.
   * Jika tidak cocok `_VERIFY_FAIL_RE`, dianggap **pass** bila memenuhi salah satu:
     * `is_verify_cmd and has_exit0` (perintah verifikasi yang cocok [`_VERIFY_EXIT0_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L397-L402)), **atau**
     * `has_pass_metric and (has_exit0 or not _ERROR_SIGNAL_RE.search(resp_text))` (cocok [`_VERIFY_PASS_METRICS_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L403-L406), misalnya `\d+ passed`, `Ran \d+ tests in ... OK`, `test result: ok`, `Project build complete`, `All tests passed`, disertai exit code 0 atau tanpa `_ERROR_SIGNAL_RE`).
   * Setiap pass baru menimpa `latest_pass` dan me-reset `has_failure_after_pass = False`.
4. **Syarat akhir pada hasil `latest_pass`**:
   * Ada `latest_pass` dan `has_failure_after_pass` bernilai `False` (tidak ada kegagalan setelah pass terakhir).
   * Respons pass berada di ekor percakapan: `latest_pass["resp_idx"] >= n - 6`.
   * Call pass berjarak cukup dari awal jendela: `latest_pass["call_idx"] > start_idx + 2`.
   * Didahului sinyal kerja/debugging: `latest_pass["prior_failures"] >= 1` **atau** `latest_pass["prior_writes"] >= 2`.

#### B. Syarat Tambahan di Pemanggil (`_apply_epoch_compaction`)
Sebelum memanggil `detect_verified_success_in_tail(contents, start_idx=verify_start_idx)` di [src/frostbyte/mitm_summarizer.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2728-L2751):
* `verify_compact` aktif dan tidak dalam cooldown (`verify_compact_cooldown_sec` default `180` detik sejak epoch sebelumnya dibuat).
* Jumlah pesan setelah `prev_k` minimal `min_verify_msgs + kept_guard` (dengan `min_verify_msgs = max(6, verify_compact_min_messages)` default `12`, dan `kept_guard = max(4, min(compact_keep_recent_turns, 12))` jika `best is not None`).
* Total karakter tail memenuhi `tail_total_chars >= max(min_meaningful_delta, int(verify_compact_min_chars))` (default `verify_compact_min_chars = 100_000`).
* Jika sudah ada epoch sebelumnya (`best is not None`), jarak pemanggilan pass dari batas epoch sebelumnya harus memenuhi `(verify_info["call_idx"] - prev_k) >= min_verify_msgs`. Jika seluruh syarat terpenuhi, `verify_triggered = True` menurunkan ambang minimum pesan/karakter untuk memicu compaction.