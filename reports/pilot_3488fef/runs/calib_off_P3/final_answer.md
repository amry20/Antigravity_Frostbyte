Mekanisme *hard gate* anti-halusinasi diimplementasikan secara terpusat di [src/frostbyte/edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py) dan diorkestrasi oleh tool MCP `read_slices()` serta `apply_edits()` di [src/frostbyte/composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py).

---

### 1. Pelacak Bacaan Raw (`ReadTracker`): Deteksi Perubahan Eksternal & Cakupan Rentang Baris

Komponen utama: kelas `ReadTracker` dan `_FileReadState` di [edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L88-L457), serta pemanggilannya di `apply_edits()` ([composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L1382-L1401)).

#### A. Pemeriksaan Perubahan File Eksternal
1. **Signature file berbasis `stat`**:
   - `_norm_key(path)` ([edit_guards.py:47-52](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L47-L52)) menormalisasi path (`path.resolve()` + `os.path.normcase`).
   - `_file_sig(path)` ([edit_guards.py:55-60](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L55-L60)) mengambil tuple `(int(st.st_mtime_ns), int(st.st_size))` dari `path.stat()`.
2. **Invalidasi otomatis saat pengecekan edit (`ReadTracker.check_edit`)**:
   - Di [edit_guards.py:394-414](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L394-L414), di bawah `self._lock`, tracker menyinkronkan snapshot persisten (`read_tracker_state.json`) melalui `_sync_persisted_locked()` ([L110-L155](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L110-L155)) dengan membandingkan `(st_mtime_ns, st_size, st_ino)` terhadap `self._persist_sig`.
   - Lalu ia membandingkan `st.sig != cur_sig` (`cur_sig = _file_sig(path)`). Jika berbeda, berarti file berubah di luar `ReadTracker` sejak terakhir dibaca; entri langsung dihapus (`self._files.pop(key, None)`) dan `st` menjadi `None` sehingga kredit bacaan lama dianggap hangus.
3. **Invalidasi saat pencatatan & race check (`_get_or_create_locked`, `record_raw`)**:
   - Dalam `_get_or_create_locked()` ([edit_guards.py:211-L228](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L211-L228)), jika `st.sig != sig`, seluruh `raw_ranges` dikosongkan, `nav_only` di-reset ke `False`, dan `partial_cutoff` di-reset ke `None`.
   - `record_raw()` ([L230-L249](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L230-L249)) juga memverifikasi ulang `_file_sig(path) == sig` di dalam `_mutation_locked()` agar bacaan yang diambil sebelum penulisan konkuren tidak ikut dikreditkan.
4. **Pembaruan kredit setelah tulis internal (`record_edited_ranges`)**:
   - Setelah `apply_edits()` berhasil menulis ke disk (atau memulihkan file saat rollback verifikasi), `record_edited_ranges()` ([edit_guards.py:268-318](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L268-L318)) memperbarui `st.sig` ke signature baru tanpa menghapus baris lain yang sudah dibaca; rentang di bawah area edit digeser sesuai `line_delta` dan digabung dengan rentang yang baru diedit (untuk file baru, `record_written()` menandai `(1, total_lines)`).

#### B. Cakupan Rentang Baris & Aturan Blokir
1. **Penggabungan interval (`_merge_ranges`)**:
   - [edit_guards.py:63-76](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L63-L76) mengurutkan pasangan `(start, end)` 1-based dan menggabungkan interval yang bertumpuk atau bersebelahan (`s <= pe + 1`).
2. **Pengecekan cakupan (`_ranges_cover`)**:
   - [edit_guards.py:79-85](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L79-L85) mengembalikan `True` hanya jika ada satu interval tergabung `(s, e)` yang sepenuhnya mencakup target (`s <= start and end <= e`).
   - Dalam `apply_edits()`, rentang target `(target_start, target_end)` diambil dari `start_line/end_line`, `out_span` hasil `_apply_symbol_edit()`, atau `locate_target_line_span()` ([edit_guards.py:580-595](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L580-L595)) untuk edit berbasis `target`.
3. **Urutan keputusan di `check_edit()` ([edit_guards.py:415-457](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L415-L457))**:
   - Jika `_ranges_cover(st.raw_ranges, target_start, target_end)` bernilai `True` $\rightarrow$ lolos (`None`).
   - Jika `st.nav_only` (file hanya dilihat lewat `skeleton`/`outline`/`signatures_only` via `record_nav_only`) $\rightarrow$ **blokir**.
   - Jika `st.partial_cutoff is not None and target_end > st.partial_cutoff` (target melewati batas pemotongan `[PARTIAL]`) $\rightarrow$ **blokir**.
   - Jika `require_raw_read=True` dan `st is None` / `not st.raw_ranges` / rentang belum tercakup $\rightarrow$ **blokir** dan lampirkan perintah `fb_read_slices` yang disarankan (plus cuplikan baris target dari `_raw_credit_snippet` jika `not dry_run` di `apply_edits()`).

---

### 2. Validasi Import Python Lokal (Gate #2): Modul Dinamis & Saran Simbol

Komponen utama: `check_python_local_imports()` dan fungsi pembantunya di [edit_guards.py:602-880](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L602-L880), dipanggil di `apply_edits()` ([composite_tools.py:1462-1484](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L1462-L1484)).

#### A. Alur Resolusi & Dukungan Multi-File Staged
- `_collect_from_imports()` ([L784-L799](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L784-L799)) mem-parse AST dan mengambil seluruh `ast.ImportFrom` (kecuali `alias.name == "*"`). `check_python_local_imports()` hanya memeriksa `(level, module, name)` baru yang belum ada di `orig_text`.
- `_candidate_pkg_roots()` ([L718-L741](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L718-L741)) dan `_resolve_local_module_file()` ([L744-L781](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L744-L781)) memetakan import relatif (`level > 0`) dan absolut lokal (mencari di `root`, `root/src`, `cwd`, `cwd/src`, serta hingga 5 direktori induk) ke file `.py` atau `__init__.py`. Modul stdlib/eksternal yang tidak cocok diabaikan.
- `_get_module_exports(module_path, staged=staged)` ([L682-L715](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L682-L715)) membaca konten dari `staged` lebih dulu (jika modul target ikut diedit/dibuat dalam batch `fb_apply_edits` yang sama) sebelum membaca disk dengan cache `_EXPORT_CACHE` berbasis `(_norm_key, _file_sig)`.

#### B. Penanganan Modul Dinamis (`is_dynamic`)
- `_extract_module_exports_from_tree(tree, module_path)` ([edit_guards.py:606-679](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L606-L679)) menelusuri statement level modul dan blok bercabang (`If`, `Try`, `With`) lewat `_collect_stmts()`, mengumpulkan nama dari `FunctionDef`/`AsyncFunctionDef`, `ClassDef`, `Assign`/`AnnAssign`/`AugAssign` (termasuk literal string pada `__all__`), `Import`/`ImportFrom`, serta submodul/subpaket di folder yang sama bila targetnya `__init__.py`.
- Flag `is_dynamic = True` diset pada dua kondisi:
  1. Modul mendefinisikan `def __getattr__` atau `async def __getattr__` ([L614-L616](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L614-L616)).
  2. Modul memiliki re-export wildcard `from ... import *` (`alias.name == "*"` pada `ast.ImportFrom`, [L648-L649](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L648-L649)).
- Di `check_python_local_imports()` ([L860-L861](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L860-L861)):
  ```python
  if is_dynamic or name in exports:
      continue
  ```
  Modul dinamis langsung dilewati agar simbol yang diekspor secara dinamis atau via `*` tidak ditolak sebagai false positive. Untuk paket `__init__.py`, juga dicek apakah `name` merujuk ke submodul/subpaket saudara (`{name}.py` atau `{name}/__init__.py`) di [L864-L868](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L864-L868).

#### C. Pembentukan Saran Simbol (`_suggest_symbols`)
- Jika simbol tidak ditemukan, `_suggest_symbols(missing, exports, limit=5)` ([edit_guards.py:802-L820](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L802-L820)) menggabungkan dua metode atas `sorted(exports)`:
  1. **Kecocokan string mirip**: `difflib.get_close_matches(missing, public_or_all, n=limit, cutoff=0.4)`.
  2. **Overlap token CamelCase / snake_case**: memecah `missing` dengan regex `r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+"` (token panjang $\ge 3$, huruf kecil), lalu menilai kandidat non-dunder (`not name.startswith("__")`) yang belum masuk `close` berdasarkan jumlah token yang muncul di `name.lower()`, diurutkan menurut `(-hits, name)`.
- Gabungan hingga 5 kandidat terbaik ditambahkan ke pesan error: `Similar available symbols: ...`.

---

### 3. Snap-to-Function agar Fungsi Tidak Terpotong di Tengah (Gate #3)

Komponen utama: `snap_end_line_to_function()`, `_python_function_spans()`, dan `_brace_function_span()` di [edit_guards.py:32-44, 887-992](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L887-L992), dipanggil dari `read_slices()` ([composite_tools.py:830-902](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L830-L902)).

1. **Pemicu di `read_slices()`**:
   - Saat blok output melebihi batas byte (`item_limit` atau `max_bytes`), `read_slices()` memotong per baris utuh sampai kapasitas tersisa dan mencatat nomor baris terakhir yang termuat sebagai `last_kept_line` ([composite_tools.py:821-829](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L821-L829)).
   - Jika bukan mode multi-sibling berkelanjutan (`not will_continue_siblings`) dan berasal dari irisan file raw, ia memanggil `snap_end_line_to_function(..., cut_line=last_kept_line, requested_end=r_end, slack_bytes=SNAP_FUNCTION_SLACK_BYTES)` dengan kelonggaran default `SNAP_FUNCTION_SLACK_BYTES = 1536` byte (1,5 KiB) ([edit_guards.py:32](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L32)).
2. **Penentuan akhir fungsi (`snap_end_line_to_function`)**:
   - **File Python** (`ext in PYTHON_SOURCE_SUFFIXES`): `_python_function_spans(path, lines)` ([L891-L916](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L891-L916)) mem-parse AST (dengan cache `_PY_FUNC_SPANS_CACHE` berbasis `_file_sig`), mengumpulkan semua `FunctionDef`/`AsyncFunctionDef` sebagai `(lineno, end_lineno, name)`, lalu mengurutkannya berdasarkan ukuran rentang `(e - s, s)` **menaik** agar fungsi terdalam yang melingkupi `cut_line` (`s <= cut_line < e`) dipilih lebih dulu.
   - **Bahasa berbasis kurung kurawal** (`_BRACE_LANG_EXTS`: `.js`, `.ts`, `.go`, `.rs`, `.c`, `.cpp`, `.java`, dll.): `_brace_function_span(lines, cut_line)` ([L919-L950](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L919-L950)) memindai hingga 80 baris ke atas untuk header yang cocok dengan `_BRACE_FN_HDR_RE`, lalu menghitung kedalaman `{` dan `}` ke bawah (maksimal `cut_line + 120` baris) hingga `saw_open and depth <= 0`.
3. **Batas slack & pencatatan kredit bacaan**:
   - `target_end = min(fn_end, requested_end, total)` ([L983](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L983)) memastikan snap tidak melewati batas `requested_end` maupun akhir file.
   - Byte tambahan dari `cut_line + 1` sampai `target_end` (dalam format `"{idx}: {line}\n"`) dijumlahkan; jika melebihi `slack_bytes` (`1536` B), snap dibatalkan (`return None`).
   - Jika muat, `read_slices()` menambahkan sisa baris fungsi tersebut, menaikkan `effective_max_bytes` hingga `max_bytes + SNAP_FUNCTION_SLACK_BYTES`, memanggil `tracker.record_raw(..., partial_cutoff=None if snapped_complete else last_kept_line)` ([composite_tools.py:865-870](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L865-L870)), dan memberi catatan `[snapped to end of '<fn>' at L<line>]` (atau `[PARTIAL: snapped to end of ...]` bila masih ada baris di luar fungsi tersebut yang terpotong).