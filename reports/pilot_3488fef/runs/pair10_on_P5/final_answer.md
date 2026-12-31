Berdasarkan implementasi aktual di repositori ini, berikut penjelasan teknis untuk keempat mekanisme tersebut:

---

### 1. Pemilihan Batas Pemotongan History terhadap Pasangan Tool Call dan `keep_recent_turns`

Pemilihan batas (*split boundary*) utama dikendalikan di [epoch_compactor.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py) dan dieksekusi dengan jalur fallback di [mitm_summarizer.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py):

1. **Keseimbangan `functionCall` / `functionResponse` (`prefix_balanced`)**:
   - [`_compute_prefix_call_balance`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L159-L243) melakukan satu pass $O(N)$ atas `contents` untuk menghasilkan `prefix_balanced` (ekuivalen dengan [`_all_tool_calls_balanced`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L122-L156)`(contents[:idx])`).
   - Setiap `functionCall` dicatat ke antrean `pending` sebagai `(call_id, name)`. Setiap `functionResponse` mencocokkan entri `pending` dengan `name` sama (dan `id == call_id` jika `response_id` bertipe `str`).
   - `prefix_balanced[idx]` bernilai `True` hanya jika seluruh pesan `0..idx-1` valid secara struktural, tidak ada `functionResponse` yatim (*orphan*), dan tidak ada `functionCall` yang belum berpasangan hingga indeks `idx`.
   - Pass ini juga melacak posisi masalah lama (`prefix_ancient_max_pos`, `max_unmatched_fc_pos`, `max_orphan_fr_pos`).

2. **Validasi Titik Batas Lengkap ([`_is_complete_boundary_at`](file:///d:/National%20Seismic%20RTK/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L246-L273) / [`is_complete_compaction_boundary`](file:///d:/National%20Seismic%20RTK/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L276-L280))**:
   Suatu indeks `idx >= 2` sah sebagai batas pemotongan jika semua syarat berikut terpenuhi:
   - `contents[idx]` lolos [`is_fresh_user_text_turn`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L92-L109): `role == "user"`, tidak mengandung `functionCall`/`functionResponse`, dan memiliki teks non-thought non-kosong yang bukan sekadar wrapper/marker harness Codex ([`_is_codex_harness_injection`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L85-L89)).
   - `contents[idx - 1]` memiliki `role == "model"`, memuat minimal satu part teks non-thought tidak kosong, serta **tidak** mengandung `functionCall` maupun `functionResponse` (menjamin giliran model sebelum batas sudah benar-benar selesai).
   - `prefix_balanced[idx]` bernilai `True` (semua tool call sebelum `idx` tertutup).

3. **Penentuan Indeks Potong terhadap `keep_recent_turns` ([`_find_compaction_target`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L283-L330))**:
   - Nilai default `DEFAULT_COMPACT_KEEP_RECENT_TURNS = 8` didefinisikan di [tail_condenser.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L39). Bila `len(contents) < 3`, fungsi mengembalikan `0`.
   - Penentuan titik awal mundur (`start_idx`):
     - Jika ujung `contents[n - 1]` lolos `_is_complete_boundary_at`: bila `keep == 0` langsung kembalikan `n - 1`; bila `keep > 0`, mulai pencarian dari `start_idx = n - 2`.
     - Jika ujung `contents[-1]` berupa `is_fresh_user_text_turn` tetapi `n - 1` bukan batas lengkap (misalnya beberapa pesan user berurutan karena injeksi `<SYSTEM_MESSAGE>` setelah prompt user): ia berjalan mundur selama masih `is_fresh_user_text_turn` untuk mencari `anchor` terdekat yang lolos `_is_complete_boundary_at`. Jika ditemukan, kembalikan `anchor` (bila `keep == 0`) atau mulai dari `start_idx = anchor - 1`.
     - Jika keduanya tidak terpenuhi, kembalikan `0`.
   - Dari `start_idx` mundur hingga `1`, setiap indeks yang lolos `_is_complete_boundary_at` dikumpulkan ke `valid`. Begitu `len(valid) >= keep`, fungsi mengembalikan `valid[-1]` sehingga tepat `keep` turn Q&A user terbaru tetap utuh di tail. Jika jumlah batas valid kurang dari `keep`, ia mengembalikan `valid[-1]` yang tersedia atau `0`.

4. **Jalur Fallback di [`_apply_epoch_compaction`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2644-L3000)**:
   Jika `_find_compaction_target` menghasilkan `0` (atau gagal melewati `_compact_gate` / tidak melampaui `prev_k`) saat loop tool panjang atau ukuran tail mencapai `runaway_chars`:
   - **Relaksasi jumlah turn**: mencari `valid_boundaries` (tetap lewat `_is_complete_boundary_at`) dengan jumlah turn lebih sedikit dari `compact_keep_recent_turns`.
   - **Mid-turn split ([`_is_mid_split`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2836-L2850))**: memotong pada pesan `model` (tanpa `functionResponse`) yang didahului `user` atau `functionResponse`, tetap mensyaratkan `prefix_balanced[idx] == True` sambil menyisakan tail (`eff_keep_tail` atau `4` pesan saat runaway).
   - **Ancient unbalanced fallback ([`_prefix_only_ancient_unbalanced`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2886-L2956))**: jika ketidakseimbangan hanya berasal dari `functionCall` sangat lama yang dibatalkan/tertinggal (`0 <= prefix_ancient_max_pos[idx] <= idx - 5`, `idx > max_unmatched_fc_pos`, dan `idx > max_orphan_fr_pos`) sementara seluruh tail pasca-potong seimbang (`_all_tool_calls_balanced(contents[idx:])`), pemotongan tetap diizinkan agar compaction tidak macet permanen.

---

### 2. Perhitungan Kunci Cache Epoch dan Field yang Sengaja Dikecualikan

1. **Hashing Prefiks Pesan**:
   - [`prefix_hashes`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L292-L302) menghitung hash SHA-256 berantai atas `messages[0..i]` dengan memasukkan `_dumps(msg)` diikuti separator `b"\x00"` untuk setiap pesan. Nilai `hashes[k - 1]` menjadi `raw_prefix_hash` bagi batas potong `k`.

2. **Rumus Kunci Cache Utama ([`_epoch_cache_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L333-L346))**:
   ```python
   payload = _dumps([format_version, model, raw_prefix_hash])
   return hashlib.sha256(payload.encode("utf-8")).hexdigest()
   ```
   Kunci terikat pada `format_version` (`COMPACT_FORMAT_VERSION`), `model`, dan `raw_prefix_hash`.

3. **Field yang Sengaja Dikecualikan dan Alasannya**:
   - **`context_config_hash`** diterima sebagai parameter di `_epoch_cache_key` demi kompatibilitas pemanggil, namun **sengaja dikecualikan** dari payload hash.
   - **Alasannya** (terdokumentasi di [`_epoch_cache_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L341-L343)): perubahan atau osilasi pada `systemInstruction` maupun daftar `tools` tidak boleh membatalkan (*invalidate*) epoch yang sudah dikompaksi atau menyebabkan lookup cache mundur/regresi ke batas epoch yang lebih lama.
   - Untuk kompatibilitas baca mundur, [`_find_best_compact_epoch`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2535-L2555) tetap memeriksa [`_legacy_epoch_cache_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L349-L356) (yang masih menyertakan `context_config_hash` dalam `[format_version, model, context_config_hash, raw_prefix_hash]`) bila entri lama masih tersimpan.

---

### 3. Konsolidasi State Multi-Epoch: Kapan Terjadi dan Apa yang Dilakukan

1. **Kapan Dipicu**:
   - Kedalaman rantai epoch `eff_depth` dihitung dari `chain_depth` atau melalui [`extract_compact_chain_depth`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L483-L497)`(prior_clean) + 1` (membaca `chain_depth=<N>` di header `[FROSTBYTE_AUTO_COMPACT ...]`, atau fallback menghitung kemunculan `## Prior Epoch State` dan `## Consolidated Epoch Archive`).
   - Konsolidasi dipanggil ketika terdapat `prior_summary` non-kosong **dan `eff_depth > 3`** (epoch ke-4 ke atas), baik di jalur deterministik ([`build_compaction_pair`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L1497-L1505) dengan `budget=max(256, int(rem * 0.32))`, menghasilkan section `## Consolidated Epoch Archive (epochs 1..{eff_depth - 1})`) maupun jalur LLM prompt ([`build_llm_compaction_prompt`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L1687-L1697) dengan `budget=max(1_200, int(budget * 0.45))`).

2. **Apa yang Dilakukan [`consolidate_prior_epoch_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L511-L677)**:
   - **Klasifikasi per bagian**: mem-parsing baris `prior_summary` (melewati header `[FROSTBYTE_AUTO_COMPACT` dan boilerplate pembuka) berdasarkan heading `## ...` ke bucket `goals`, `ideas`, `constraints`, `files` (`file_entries`), `decisions`, `open` (`open_tasks`), `commands`, dan `misc`.
   - **Proteksi tag keputusan**: bullet bertag `[IMPLEMENTED]` atau `[PROPOSED` dicegah agar tidak terserap ke `file_entries`; `[PROPOSED` diarahkan ke `open_tasks`, `[open:` ke `ideas`, serta `[IMPLEMENTED]` / `"root cause"` ke `decisions`.
   - **Deduplikasi file**: baris file (mengandung path dalam backtick, `sha256:`, `syms=[`, atau `read_syms=[`) dideduplikasi berdasarkan `_norm_dedup_path(fpath)` — baris terbaru menimpa yang lama (menjaga `sha256` terbaru), sementara simbol dari `syms=[...]` / `read_syms=[...]` digabung unik.
   - **Pemangkasan & penyusunan ulang terstruktur** (dengan header `"Consolidated across {max(1, chain_depth - 1)} prior epochs (intermediate trial-and-error logs pruned):"`):
     - `### Prior Ideas (protected)` & `### Prior Constraints (protected)`: dipertahankan utuh.
     - Goals: jika lebih dari 3, hanya goal awal (`goals[0]`) dan 2 goal terakhir (`goals[-2:]`).
     - `### Prior Files`: maksimal 18 entri terakhir, dengan `syms=[...]` digabung hingga maks 12 simbol per file.
     - `### Prior Decisions`: maksimal 10 entri terakhir.
     - Commands: maksimal 4 entri terakhir (memangkas log trial-and-error perantara).
     - `### Prior Open & Proposed Tasks ...`: maksimal 8 entri terakhir.
     - Fallback `misc_lines[-8:]` hanya jika hasil masih `<= 2` baris.
   - **Enforce `budget`**: menambahkan baris satu per satu sampai batas karakter `budget` (atau memotong `prior_clean[:budget]` jika tidak ada baris yang muat).

---

### 4. Syarat Tail Percakapan Dideteksi Berakhir dengan Verifikasi Uji/Build Sukses

Logika deteksi berada di [`detect_verified_success_in_tail`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L680-L773) dan dibatasi oleh kondisi gate di [`_apply_epoch_compaction`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2725-L2751):

1. **Syarat Struktural & Pemindaian di `detect_verified_success_in_tail`**:
   - **Panjang tail minimum**: `len(contents) - start_idx >= 6`.
   - **Pelacakan write & command** (dari `start_idx` hingga `n - 1`):
     - `functionCall` ke tool tulis (`eff_name in _WRITE_TOOL_NAMES`) menaikkan penghitung `prior_writes`.
     - `functionCall` ke eksekusi perintah (`name in _EAGER_RESPONSE_TOOL_NAMES` atau `eff_name in {"fb_execute", "ctx_execute"}`) diekstrak perintahnya dari argumen `CommandLine`/`command`/`cmd`/`script`/`code` dan ditandai `is_verify_cmd` jika cocok [`_VERIFY_CMD_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L386-L396) (seperti `pytest`, `unittest`, `cargo test/check/build`, `go test/build/vet`, `npm/yarn/pnpm test/build`, `vitest`, `jest`, `cmake --build`, `make`, `mypy`, `pyright`, `ruff check`, `tsc`, dll.).
   - **Evaluasi `functionResponse`** (teks respons diekstrak hingga `budget=4_000`):
     - Jika cocok [`_VERIFY_FAIL_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L407-L414) (exit/return code non-nol, `\d+ failed/errors`, `FAILED`, `Traceback`, `AssertionError`, `fatal error:`): menaikkan `prior_failures`, dan bila sudah ada `latest_pass`, menyetel `has_failure_after_pass = True`.
     - Jika tidak gagal, dicatat sebagai `latest_pass` (dan me-reset `has_failure_after_pass = False`) apabila memenuhi salah satu:
       - `(is_verify_cmd and has_exit0)` — perintah verifikasi yang keluar dengan [`_VERIFY_EXIT0_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L397-L402), **atau**
       - `(has_pass_metric and (has_exit0 or not _ERROR_SIGNAL_RE.search(resp_text)))` — output cocok [`_VERIFY_PASS_METRICS_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L403-L406) (`\d+ passed`, `Ran \d+ tests ... OK`, `test result: ok`, `Project build complete`, `All tests passed`) serta punya exit code 0 atau bebas sinyal error [`_ERROR_SIGNAL_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L64-L66).
   - **Syarat validasi akhir**:
     - Ada `latest_pass` dan **tidak** ada kegagalan sesudahnya (`not has_failure_after_pass`).
     - **Recency**: `latest_pass["resp_idx"] >= n - 6` (respons sukses berada di 6 pesan terakhir).
     - **Jarak dari awal scan**: `latest_pass["call_idx"] > start_idx + 2`.
     - **Ada riwayat debugging/edit sebelumnya**: `prior_failures >= 1` **atau** `prior_writes >= 2`.

2. **Syarat Tambahan di Pemanggil (`_apply_epoch_compaction`)**:
   - `verify_compact=True` dan tidak sedang dalam cooldown (`verify_compact_cooldown_sec`, default `180` detik sejak `created_at` epoch sebelumnya).
   - Jumlah pesan setelah epoch sebelumnya memenuhi `(n - prev_k) >= min_verify_msgs + kept_guard` (dengan `min_verify_msgs = max(6, verify_compact_min_messages)`).
   - Ukuran tail memenuhi `tail_total_chars >= max(min_meaningful_delta, verify_compact_min_chars)`.
   - Jika sudah ada epoch sebelumnya (`best is not None`), jarak pemanggilan perintah verifikasi dari epoch sebelumnya harus memenuhi `(verify_info["call_idx"] - prev_k) >= min_verify_msgs`.