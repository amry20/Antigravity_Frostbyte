Berdasarkan implementasi aktual pada [src/frostbyte/epoch_compactor.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py) dan pemanggil utamanya di [src/frostbyte/mitm_summarizer.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py), berikut penjelasan teknis dari keempat mekanisme tersebut:

---

### 1. Pemilihan Batas Pemotongan History terhadap Pasangan Tool Call & `keep_recent_turns`

Logika utamanya berada di [src/frostbyte/epoch_compactor.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py):

1. **Keseimbangan Pasangan Tool Call (`_compute_prefix_call_balance` & `_all_tool_calls_balanced`)**
   - `_compute_prefix_call_balance(contents)` ([L159-L243](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L159-L243)) melakukan satu pass $O(N)$ pada `contents` untuk menghasilkan `prefix_balanced[idx]` (ekuivalen $O(1)$ dari `_all_tool_calls_balanced(contents[:idx])` di [L122-L156](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L122-L156)).
   - Setiap `functionCall` mendorong `(call_id, name)` ke `strict_pending`. Setiap `functionResponse` mencocokkan entri pertama dengan `name == response["name"]` dan `(not isinstance(rid, str) or rid == cid)` lalu mem-*pop*-nya.
   - Jika ditemukan `functionResponse` tanpa pasangan (`match is None`) atau struktur pesan/`parts` tidak valid, `strict_valid` menjadi `False`. `prefix_balanced[pos + 1]` bernilai `True` hanya jika `strict_valid` masih `True` dan `strict_pending` kosong.

2. **Syarat Titik Batas Lengkap (`_is_complete_boundary_at` & `is_complete_compaction_boundary`)**
   - `_is_complete_boundary_at(contents, idx, prefix_balanced)` ([L246-L273](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L246-L273)) dan wrapper-nya `is_complete_compaction_boundary` ([L276-L280](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L276-L280)) mensyaratkan agar pemotongan tepat sebelum `contents[idx]` memenuhi:
     - `2 <= idx < len(contents)`.
     - `contents[idx]` lolos `is_fresh_user_text_turn` ([L92-L109](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L92-L109)): `role == "user"`, `parts` valid dan tidak kosong, **tidak** berisi `functionCall`/`functionResponse`, serta memiliki minimal satu part teks non-`thought` yang tidak kosong dan bukan injeksi harness Codex (`_is_codex_harness_injection`, [L85-L89](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L85-L89)).
     - `contents[idx - 1]` memiliki `role == "model"`, memiliki minimal satu part teks non-`thought` yang tidak kosong, dan **tidak** mengandung `functionCall` atau `functionResponse` (jawaban final model selesai).
     - Seluruh tool call di prefix `contents[:idx]` seimbang (`prefix_balanced[idx]` atau `_all_tool_calls_balanced(contents[:idx])`).

3. **Pemilihan Batas dengan `keep_recent_turns` (`_find_compaction_target`)**
   - `_find_compaction_target(contents, keep_recent_turns=DEFAULT_COMPACT_KEEP_RECENT_TURNS, *, prefix_balanced=None)` ([L283-L330](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L283-L330), dengan `DEFAULT_COMPACT_KEEP_RECENT_TURNS = 8` di [src/frostbyte/tail_condenser.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L39)):
     - Bila `n < 3`, mengembalikan `0`. Jika `prefix_balanced is None and n >= 12`, menghitung `_compute_prefix_call_balance(contents)`.
     - **Penentuan jangkar (`start_idx`)**:
       - Jika `contents[n - 1]` memenuhi `_is_complete_boundary_at`: bila `keep == 0` langsung kembalikan `n - 1`; bila `keep > 0`, mulai dari `start_idx = n - 2`.
       - Jika tidak, tetapi `is_fresh_user_text_turn(contents[-1])` bernilai `True` (mis. prompt user diikuti pesan `<SYSTEM_MESSAGE>` beruntun), fungsi berjalan mundur dari `n - 2` selama masih `is_fresh_user_text_turn` untuk mencari `anchor` pertama yang memenuhi `_is_complete_boundary_at` (mengembalikan `0` jika tidak ketemu, `anchor` jika `keep == 0`, atau `start_idx = anchor - 1`).
       - Jika `contents[-1]` bukan fresh user turn (mis. masih di tengah rangkaian tool call), fungsi mengembalikan `0`.
     - **Penghitungan `keep` turn terbaru**: Dari `start_idx` mundur hingga `1`, setiap indeks yang memenuhi `_is_complete_boundary_at` ditambahkan ke `valid`. Begitu `len(valid) >= keep`, `valid[-1]` dikembalikan (atau `valid[-1]` jika total yang ditemukan `< keep`, atau `0` jika kosong). Ini menjamin `keep` turn Q&A user lengkap terbaru tetap berada verbatim di ekor.
   - *Catatan pemanggil*: Di [src/frostbyte/mitm_summarizer.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2770-L2855), jika `_find_compaction_target` mengembalikan `0` atau `<= prev_k` saat ekor sangat panjang (`active_len >= 12` atau `tail_total_chars >= runaway_chars`), pemanggil dapat melakukan fallback ke kandidat `_is_complete_boundary_at` terdekat atau mid-turn split (`_is_mid_split`, [L2836-L2849](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2836-L2849)) pada batas `model` (tanpa `functionResponse`) yang tetap menjaga `prefix_balanced[idx]` atau `_all_tool_calls_balanced(contents[idx:])`. Di [src/frostbyte/checkpoint_compactor.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/checkpoint_compactor.py#L283-L285), pemanggil mencoba bertahap `keep in (4, 2, 1, 0)`.

---

### 2. Perhitungan Kunci Cache Epoch & Field yang Dikecualikan

- **Fungsi utama**: `_epoch_cache_key(raw_prefix_hash, model, context_config_hash="", format_version=COMPACT_FORMAT_VERSION)` di [src/frostbyte/epoch_compactor.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L333-L346).
- **Cara hitung**: Mengserialisasi list `[format_version, model, raw_prefix_hash]` dengan `_dumps(...)` lalu menghasilkan digest `hashlib.sha256(payload.encode("utf-8")).hexdigest()` (`COMPACT_FORMAT_VERSION = "v2.1"` di [src/frostbyte/tail_condenser.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L35); `raw_prefix_hash` diambil dari `hashes[target - 1]` / `p_hashes[cutoff - 1]`).
- **Field yang sengaja dikecualikan & alasannya**:
  - Parameter **`context_config_hash`** tetap ada di signature fungsi untuk kompatibilitas pemanggil (mis. pada [src/frostbyte/mitm_summarizer.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L3052) dan [L3232](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L3232)), tetapi **sengaja dikecualikan** dari payload hash.
  - **Alasan** (sesuai docstring [L341-L343](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L341-L343)): agar pergeseran (*drift*) atau osilasi pada `systemInstruction` maupun `tools` (yang membentuk `context_config_hash`) tidak membatalkan (*invalidate*) cache epoch yang sudah ada atau membuat lookup mundur (*regress*) ke batas kompaksi yang lebih lama.
- **Kompatibilitas lama**: `_legacy_epoch_cache_key` ([L349-L356](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L349-L356)) masih menyertakan `context_config_hash` dalam `_dumps([format_version, model, context_config_hash, raw_prefix_hash])` dan digunakan oleh `_find_best_compact_epoch` di [src/frostbyte/mitm_summarizer.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2549-L2551) sebagai fallback lookup untuk entri cache lama.

---

### 3. Konsolidasi State Multi-Epoch (Kapan & Apa yang Dilakukan)

- **Kapan dipicu**:
  - Kedalaman rantai epoch dihitung oleh `extract_compact_chain_depth` ([L483-L497](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L483-L497)) dari `chain_depth=(\d+)` (`_CHAIN_DEPTH_RE`) pada baris pertama ringkasan sebelumnya, atau fallback `1 + txt.count("## Prior Epoch State") + txt.count("## Consolidated Epoch Archive")`.
  - Di dalam `build_compaction_pair` ([L1422-L1428](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L1422-L1428), [L1496-L1506](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L1496-L1506)) dan `build_llm_compaction_prompt` ([L1685-L1697](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L1685-L1697)), ketika `prior_clean` ada dan **`eff_depth > 3`**, fungsi `consolidate_prior_epoch_state(prior_summary, *, budget, chain_depth)` ([L511-L677](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L511-L677)) dipanggil (dengan budget `max(256, int(rem * 0.32))` pada mode deterministik dan `max(1_200, int(budget * 0.45))` pada mode LLM prompt).
- **Apa yang dilakukan `consolidate_prior_epoch_state`**:
  - Jika `prior_clean` kosong atau `budget <= 128`, langsung mengembalikan `prior_clean`.
  - Mengurai baris `prior_clean` (melewati header `[FROSTBYTE_AUTO_COMPACT` dan kalimat pembuka deterministik) lalu mengklasifikasikannya berdasarkan heading `## ...` ke bucket `goals`, `ideas`, `constraints`, `files`, `decisions`, `open`, `commands`, atau `misc`.
  - **Deduplikasi entri file & simbol**: Baris file (bucket `files` atau mengandung `sha256:`, `syms=[`, `read_syms=[`, kecuali bullet bertag `[IMPLEMENTED]`/`[PROPOSED` agar tidak terserap sebagai file) dideduplikasi berdasarkan path ternormalisasi (`_norm_dedup_path`), mempertahankan baris/`sha256` terbaru dan menggabungkan daftar `syms`/`read_syms` secara unik.
  - **Klasifikasi item bertag**: Bullet `[PROPOSED...` diarahkan ke `open_tasks`, `[open:...` ke `ideas`, dan `[IMPLEMENTED]` atau `root cause` ke `decisions`.
  - **Rekonstruksi terstruktur & pemangkasan log intermediate**:
    - Menyertakan semua `ideas` (`### Prior Ideas (protected)`) dan `constraints` (`### Prior Constraints (protected)`).
    - `goals`: jika `> 3`, hanya menyimpan goal awal dan 2 goal terakhir (`[goals[0], *goals[-2:]]`, deduplicated).
    - `### Prior Files`: maksimal 18 entri file terakhir, masing-masing dibatasi maksimal 12 simbol gabungan (`rec["syms"][:12]`).
    - `### Prior Decisions`: maksimal 10 keputusan terakhir.
    - `commands`: memangkas log trial-and-error dengan hanya menyimpan maksimal 4 perintah terakhir (`commands[-4:]`).
    - `### Prior Open & Proposed Tasks ...`: maksimal 8 tugas terakhir.
    - Fallback `misc_lines[-8:]` jika hasil di atas `<= 2` baris.
  - Memotong output secara baris-demi-baris agar total panjang karakter tidak melebihi `budget` (fallback `prior_clean[:budget]`).

---

### 4. Syarat Deteksi Verifikasi Uji/Build Sukses di Tail Percakapan

Fungsi utamanya adalah `detect_verified_success_in_tail(contents, *, start_idx=0)` di [src/frostbyte/epoch_compactor.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L680-L773):

1. **Panjang rentang minimum**: `n - start_idx >= 6`.
2. **Pemindaian pasangan perintah & respons pada `contents[start_idx:n]`**:
   - Menghitung `prior_writes` dari setiap `functionCall` yang tool efektifnya (`_resolve_mcp_tool`) ada di `_WRITE_TOOL_NAMES` (`WRITE_TOOLS` di [src/frostbyte/tool_policy.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tool_policy.py#L11)).
   - Melacak `functionCall` untuk tool eksekusi (`_EAGER_RESPONSE_TOOL_NAMES` yaitu `run_command`/`exec_command`/`shell_command`, atau `fb_execute`/`ctx_execute`) dan memeriksa string perintah terhadap `_VERIFY_CMD_RE` ([L386-L396](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L386-L396): `pytest`, `unittest`, `cargo test/check/build`, `go test/build/vet`, `npm`/`yarn`/`pnpm test/build/...`, `vitest`, `jest`, `cmake --build`, `ninja`, `make`, `idf.py build`, `mvn`, `gradle`, `dotnet`, `mypy`, `pyright`, `ruff check`, `flake8`, `eslint`, `tsc`, dll.).
   - Pada `functionResponse` terkait (`_EAGER_RESPONSE_TOOL_NAMES`, `call_mcp_tool`, `fb_execute`, `ctx_execute`), teks respons diambil hingga 4.000 karakter (`_extract_response_text`) dan dicek:
     - **Kegagalan** (`_VERIFY_FAIL_RE`, [L407-L414](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L407-L414)): exit/returncode non-zero, `\d+ failed/errors`, `FAILED`, `Traceback (most recent call last):`, `AssertionError`, `fatal error:`. Jika cocok, `prior_failures += 1` dan (bila sudah ada pass sebelumnya) menandai `has_failure_after_pass = True`.
     - **Pass** (`latest_pass`): jika tidak gagal dan memenuhi salah satu dari:
       - `is_verify_cmd and has_exit0` (`_VERIFY_EXIT0_RE`, [L397-L402](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L397-L402)), **atau**
       - `has_pass_metric` (`_VERIFY_PASS_METRICS_RE`, [L403-L406](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L403-L406): mis. `\d+ passed`, `Ran \d+ tests in ... OK`, `test result: ok`, `Project build complete`, `All tests passed`) **dan** `(has_exit0 or not _ERROR_SIGNAL_RE.search(resp_text))` (`_ERROR_SIGNAL_RE` di [src/frostbyte/tail_condenser.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/tail_condenser.py#L64-L65)).
       - Setiap `latest_pass` baru mereset `has_failure_after_pass = False`.
3. **Syarat penerimaan akhir** ([L765-L773](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/epoch_compactor.py#L765-L773)):
   - `latest_pass is not None` dan **tidak ada kegagalan setelah pass terakhir** (`not has_failure_after_pass`).
   - Posisi respons pass berada di ekor percakapan: `latest_pass["resp_idx"] >= n - 6`.
   - Posisi pemanggilan perintah pass bukan terlalu awal: `latest_pass["call_idx"] > start_idx + 2`.
   - Didahului riwayat debugging/edit: `prior_failures >= 1` **atau** `prior_writes >= 2`.
4. **Gate tambahan di pemanggil** ([src/frostbyte/mitm_summarizer.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L2725-L2750)): agar benar-benar memicu kompaksi verifikasi, `verify_compact` harus aktif, tidak sedang dalam cooldown (`verify_compact_cooldown_sec`), jumlah pesan setelah epoch sebelumnya memenuhi `min_msgs_after_epoch`, `tail_total_chars >= max(min_meaningful_delta, verify_compact_min_chars)`, dan (jika sudah ada epoch sebelumnya `best is not None`) `(call_idx - prev_k) >= min_verify_msgs`.