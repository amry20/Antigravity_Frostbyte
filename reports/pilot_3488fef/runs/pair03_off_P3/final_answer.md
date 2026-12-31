Mekanisme hard gate anti-halusinasi untuk operasi baca/edit di repositori ini diimplementasikan terutama di [edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py) dan diintegrasikan oleh tool MCP di [composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py) (serta [serena_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/serena_tools.py) untuk `check_edit` dan `check_python_local_imports`).

---

### 1. Pelacak Bacaan Raw: Perubahan File Eksternal & Cakupan Rentang Baris
Diimplementasikan oleh kelas `ReadTracker` dan `_FileReadState` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L88-L457)).

* **Identifikasi & Signature File**
  * Path dinormalisasi dengan `_norm_key()` (`path.resolve()` + `os.path.normcase`) ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L47-L52)).
  * Signature file dihitung oleh `_file_sig()` menggunakan `path.stat()` sebagai tuple `(st_mtime_ns, st_size)` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L55-L60)).

* **Pemeriksaan Perubahan File Eksternal**
  * **Saat pencatatan bacaan (`_get_or_create_locked`)**: jika `sig` saat ini berbeda dengan `st.sig` yang tersimpan (`sig is not None and st.sig is not None and st.sig != sig`), state dianggap basi (*stale*): `st.sig` diperbarui ke `sig` baru, lalu `st.raw_ranges` dikosongkan (`[]`), `st.nav_only = False`, dan `st.partial_cutoff = None` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L211-L228)).
  * **Saat validasi edit (`ReadTracker.check_edit`)**: fungsi menghitung `cur_sig = _file_sig(path)` dan menyinkronkan snapshot disk via `_sync_persisted_locked()` (membandingkan `(st_mtime_ns, st_size, st_ino)` file JSON persistensi terhadap `_persist_sig`). Jika `st is not None and st.sig != cur_sig`, entri file langsung dihapus dari cache (`self._files.pop(key, None); st = None`) sehingga kredit bacaan lama gugur ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L394-L414)).
  * **Setelah edit internal**: `ReadTracker.record_edited_ranges()` memperbarui `st.sig` ke signature pasca-tulis tanpa menghanguskan rentang lama yang tidak terdampak, serta menggeser rentang di bawah area edit sesuai `line_delta` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L268-L318)).

* **Pemeriksaan Cakupan Rentang Baris**
  * Rentang baris raw disimpan di `_FileReadState.raw_ranges` dan selalu dinormalisasi/digabung oleh `_merge_ranges()` (mengurutkan interval valid `> 0`, lalu menggabungkan interval yang overlap atau bersebelahan `s <= pe + 1`) ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L63-L76)).
  * Di `ReadTracker.check_edit(..., target_start, target_end, ...)`, validasi dilakukan bertahap:
    1. `_ranges_cover(st.raw_ranges, target_start, target_end)` memeriksa apakah terdapat satu interval `(s, e)` di `raw_ranges` yang memenuhi `s <= start and end <= e`. Jika ya, edit diizinkan (`return None`) ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L79-L85), [L415-L416](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L415-L416)).
    2. Jika tidak tercakup, `check_edit()` memblokir dengan pesan terarah pada kondisi berikut ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L425-L455)):
       * `st.nav_only` aktif (file hanya dilihat lewat `skeleton`/`outline`/`signatures_only` via `record_nav_only`) dan rentang target tidak ada di `raw_ranges`.
       * `st.partial_cutoff is not None` dan `target_end > st.partial_cutoff` (target berada di luar batas baris raw terakhir sebelum pemotongan `[PARTIAL]`).
       * `require_raw_read=True` dan file belum pernah dibaca raw sama sekali atau rentang target belum tercakup di `raw_ranges`.
  * Pemanggil di `fb_apply_edits` ([composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L1382-L1401)) meneruskan rentang target dan mengembalikan pesan blokir tersebut (beserta petunjuk `fb_read_slices`).

---

### 2. Validasi Import Python Lokal: Modul Dinamis & Saran Simbol
Diimplementasikan oleh `check_python_local_imports()` beserta helper AST-nya ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L606-L880)), dan dipanggil saat validasi `fb_apply_edits` ([composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L1462-L1484)).

* **Alur Validasi**
  1. Hanya berjalan untuk file berakhiran `PYTHON_SOURCE_SUFFIXES` dan hanya mengecek pernyataan `from ... import X` yang **baru ditambahkan** (selisih `_collect_from_imports(new_text)` terhadap `orig_text`, dengan mengabaikan `import *`) ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L784-L799), [L836-L845](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L836-L845)).
  2. `_resolve_local_module_file()` me-resolve target modul lokal terhadap `_candidate_pkg_roots()` (mendukung import relatif `level > 0` maupun absolut di `root`, `cwd`, `src`, dan hingga 5 parent directory) ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L718-L781)). Jika bukan modul lokal atau gagal di-parse, import dilewati.
  3. `_get_module_exports(target_file, staged=staged)` mengekstrak daftar ekspor dari konten `staged` (bila modul target ikut diedit dalam batch yang sama) atau dari disk (dengan cache `_EXPORT_CACHE` berbasis `_file_sig`) ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L682-L715)).

* **Penanganan Modul Dinamis**
  * `_extract_module_exports_from_tree()` menelusuri `tree.body` via `_collect_stmts()` (termasuk cabang `If`, `Try`, dan `With`) untuk mengumpulkan fungsi, kelas, assignment (termasuk string literal di `__all__`), `AnnAssign`, `AugAssign`, serta `Import`/`ImportFrom` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L606-L664)).
  * Flag `is_dynamic = True` diset jika modul target memiliki salah satu pola dinamis berikut ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L614-L617), [L646-L651](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L646-L651)):
    * Mendefinisikan `def __getattr__` / `async def __getattr__`.
    * Mengandung wildcard import/re-export `from ... import *` (`alias.name == "*"`).
  * Jika `is_dynamic` bernilai `True` (atau `name in exports`), `check_python_local_imports()` langsung melewati pengecekan simbol tersebut (`if is_dynamic or name in exports: continue`) agar tidak memblokir simbol yang diekspos secara dinamis ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L859-L861)).
  * Untuk paket (`__init__.py`), modul sibling `.py`/`.pyi` dan subpaket ber-`__init__.py` juga ikut dimasukkan ke `exports` serta dicek langsung oleh `check_python_local_imports()` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L667-L675), [L864-L868](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L864-L868)).

* **Pembuatan Saran Simbol (`_suggest_symbols`)**
  * Mengambil daftar terurut `public_or_all = sorted(exports)` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L802-L820)).
  * **Tahap 1 (Fuzzy match)**: `difflib.get_close_matches(missing, public_or_all, n=limit, cutoff=0.4)` mencari nama simbol dengan kemiripan string terdekat (default `limit=5`).
  * **Tahap 2 (Token match)**: memecah `missing` menjadi token camelCase/PascalCase/angka (`r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+"`, minimal panjang 3 karakter, huruf kecil). Untuk simbol di `public_or_all` yang belum ada di `close` dan tidak diawali `"__"`, dihitung jumlah token yang cocok sebagai substring di `name.lower()`. Kandidat diurutkan berdasarkan `(-hits, name)` lalu ditambahkan hingga total saran mencapai `limit`.
  * Hasilnya disisipkan ke pesan error sebagai `Similar available symbols: ...` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L874-L878)).

---

### 3. Snap Pemotongan di Tengah Fungsi (Mid-Function Truncation)
Diimplementasikan oleh `snap_end_line_to_function()`, `_python_function_spans()`, dan `_brace_function_span()` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L891-L992)), dengan konstanta default `SNAP_FUNCTION_SLACK_BYTES = 1536` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L32)).

* **Deteksi Batas Fungsi**
  * **Python (`PYTHON_SOURCE_SUFFIXES`)**: `_python_function_spans()` mem-parse AST file penuh (di-cache di `_PY_FUNC_SPANS_CACHE` berdasarkan `_file_sig`), mengumpulkan semua `ast.FunctionDef` dan `ast.AsyncFunctionDef` sebagai `(lineno, end_lineno, name)`, lalu mengurutkannya berdasarkan rentang terkecil `(end - start, start)` agar fungsi terdalam diprioritaskan. Dipilih rentang pertama yang memenuhi `s <= cut_line < e` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L891-L916), [L969-L974](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L969-L974)).
  * **Bahasa ber-kurung kurawal (`_BRACE_LANG_EXTS`: `.js`, `.ts`, `.go`, `.rs`, `.c`, `.cpp`, `.java`, `.kt`, `.cs`, `.swift`, `.php`, dll.)**: `_brace_function_span()` memindai ke atas maksimal 80 baris dari `cut_line` mencari header yang cocok dengan regex `_BRACE_FN_HDR_RE`, lalu menghitung kedalaman `{` dan `}` dari baris header ke bawah maksimal hingga `min(total, cut_line + 120)` sampai kurung penutup ditemukan (`saw_open and depth <= 0`) di baris setelah `cut_line` ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L36-L44), [L919-L950](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L919-L950)).

* **Penghitungan Slack & Penerapan di `fb_read_slices`**
  * `snap_end_line_to_function()` membatasi target akhir ke `target_end = min(fn_end, requested_end, total)` dan menghitung total byte baris tambahan `f"{idx}: {lines[idx - 1]}\n"` dari `cut_line + 1` hingga `target_end`. Jika `extra_bytes > slack_bytes` (`1536` byte), fungsi mengembalikan `None` (tidak di-snap) ([edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L983-L992)).
  * Di [composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L832-L870), bila slice raw terpotong (`raw_slice_meta[3]` benar dan `not will_continue_siblings`), baris tambahan hingga `snapped_end` ditambahkan ke output `kept`, `effective_max_bytes` diperlonggar hingga maksimal `max_bytes + SNAP_FUNCTION_SLACK_BYTES`, dan `tracker.record_raw(...)` mencatat `partial_cutoff = None` jika `snapped_end >= r_end` (atau tetap `last_kept_line` jika belum mencapai akhir yang diminta).