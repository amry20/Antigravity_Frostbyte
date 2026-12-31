Mekanisme *anti-hallucination hard gates* untuk operasi baca-dan-edit diimplementasikan pada [edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py) dan diintegrasikan ke alur tool MCP pada [composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py).

---

### 1. Pelacak Bacaan Raw: Deteksi Perubahan Eksternal & Cakupan Rentang Baris

Pelacakan ditangani oleh kelas [`ReadTracker`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L98-L471) dengan state per berkas [`_FileReadState`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L88-L95) (`sig`, `raw_ranges`, `nav_only`, `partial_cutoff`) di dalam `OrderedDict` LRU (`max_files=512`, minimal `32`).

- **Identitas & Signature Berkas**:
  - [`_norm_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L47-L52) me-resolve path dan menormalkan case (`os.path.normcase`).
  - [`_file_sig`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L55-L60) membentuk tuple signature `(st_mtime_ns, st_size)` dari `path.stat()`.
- **Deteksi Perubahan File Eksternal**:
  - **Saat validasi edit** ([`ReadTracker.check_edit`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L394-L457), dipanggil dari `fb_apply_edits` dan `fb_preflight_edits` di [composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L1383) & [L1911](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L1911)):
    1. Menyinkronkan state persisten dari disk via [`_sync_persisted_locked`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L110-L155).
    2. Mengambil `cur_sig = _file_sig(path)`.
    3. Jika `st is not None and st.sig != cur_sig`, credit lama dianggap basi akibat perubahan eksternal lalu entry dihapus (`self._files.pop(key, None)` dan `st = None`).
  - **Saat pencatatan bacaan baru** ([`ReadTracker.record_raw`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L230-L249) -> [`_get_or_create_locked`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L211-L228)): mengecek ulang `_file_sig(path) == sig` di dalam `_mutation_locked()`; jika `st.sig` sudah ada dan berbeda dengan `sig` baru, `st.sig` diperbarui serta `raw_ranges` di-reset ke `[]`, `nav_only = False`, dan `partial_cutoff = None`. (Pada [`record_verified_slices`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L320-L346), verifikasi juga mensyaratkan `_file_sig(candidate) == read_sig`).
  - **Saat edit oleh tool sendiri** ([`ReadTracker.record_edited_ranges`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L268-L318)): agar tidak menghanguskan baris raw yang masih valid maupun memberi credit pada baris yang belum pernah dibaca, `st.sig` diperbarui ke signature baru; rentang sebelum `min_edit` dipertahankan, rentang setelah `max_old_end` digeser sebesar `line_delta`, lalu digabungkan dengan `clean_ranges` yang baru diedit.
- **Pemeriksaan Cakupan Rentang Baris**:
  - [`_merge_ranges`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L63-L76) mengurutkan interval `(start, end)` dan menggabungkan interval yang bertumpuk atau bersebelahan (`s <= pe + 1`).
  - [`_ranges_cover`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L79-L85) memeriksa apakah terdapat satu interval gabungan `(s, e)` yang menutupi penuh target edit (`s <= start and end <= e`).
  - Di `ReadTracker.check_edit`: jika `_ranges_cover(st.raw_ranges, target_start, target_end)` bernilai `True`, edit lolos (`return None`). Jika tidak, gate memblokir dengan urutan prioritas:
    1. `st.nav_only` (hanya dilihat lewat `skeleton`/`outline`/`signatures_only` via [`record_nav_only`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L251-L256)).
    2. `st.partial_cutoff is not None and target_end > st.partial_cutoff` (target berada di luar baris terakhir sebelum batas `[PARTIAL]`).
    3. `require_raw_read=True` ketika `st is None` atau `raw_ranges` tidak mencakup rentang target.

---

### 2. Validasi Import Python Lokal: Penanganan Modul Dinamis & Saran Simbol

Mekanisme Gate #2 dijalankan oleh [`check_python_local_imports`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L823-L880) (dipanggil dari `fb_apply_edits` di [composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L1469-L1477)).

- **Lingkup & Resolusi Target**:
  - Membandingkan hasil [`_collect_from_imports`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L784-L799) pada `new_text` dan `orig_text` untuk memeriksa hanya `from ... import X` yang baru ditambahkan (`from ... import *` dilewati).
  - Resolusi modul lokal memakai [`_candidate_pkg_roots`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L718-L741) dan [`_resolve_local_module_file`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L744-L781) (mendukung import relatif `level > 0` maupun absolut di `root`, `root/src`, `cwd`, `cwd/src`, serta parent directories).
  - Ekspor modul diambil melalui [`_get_module_exports`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L682-L715), yang membaca AST dari `staged[resolved]` terlebih dahulu (mendukung edit multi-file bersamaan) atau dari disk dengan cache `_EXPORT_CACHE` berdasar `_file_sig`.
- **Penanganan Modul Dinamis**:
  - [`_extract_module_exports_from_tree`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L606-L679) mengembalikan `(exports, is_dynamic)`.
  - Flag `is_dynamic = True` diaktifkan jika di modul target ditemukan:
    1. Definisi fungsi/async fungsi `__getattr__` (`node.name == "__getattr__"` pada `ast.FunctionDef` / `ast.AsyncFunctionDef`), atau
    2. Wildcard re-export `from ... import *` (`alias.name == "*"` pada `ast.ImportFrom`).
  - Simbol lain dikumpulkan dari `FunctionDef`, `AsyncFunctionDef`, `ClassDef`, `Assign` (termasuk elemen string literal di `__all__`), `AnnAssign`, `AugAssign` (termasuk `__all__ += [...]`), `Import`, `ImportFrom`, serta rekursi ke `If`, `Try`, dan `With`. Untuk `__init__.py`, sibling `.py`/`.pyi` dan subpackage ber-`__init__.py` ikut dimasukkan ke `exports`.
  - Di `check_python_local_imports` ([L860-L861](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L860-L861)), jika `is_dynamic` bernilai `True` (atau `name in exports`), validasi langsung melewati simbol tersebut (`continue`) sehingga modul dinamis tidak memicu penolakan palsu. (Khusus `__init__.py`, juga dicek keberadaan file `name.py` atau `name/__init__.py` di direktori paket).
- **Pembuatan Saran Simbol**:
  - Saat simbol tidak ditemukan, dipanggil [`_suggest_symbols`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L802-L820) (`limit=5`):
    1. **Kemiripan string**: menjalankan `difflib.get_close_matches(missing, sorted(exports), n=limit, cutoff=0.4)`.
    2. **Pencocokan token**: memecah `missing` menjadi token camelCase/snake_case/angka (`r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+"`, minimal 3 karakter, lowercase).
    3. **Skoring**: untuk kandidat di luar `close` dan bukan dunder (`not name.startswith("__")`), menghitung jumlah token yang muncul di `name.lower()`, lalu mengurutkan menurut `(-hits, name)`.
    4. **Penggabungan**: menggabungkan hasil `close` lalu `scored` hingga maksimal `limit` simbol, yang dicetak di akhir pesan error sebagai `Similar available symbols: ...`.

---

### 3. Snap Pemotongan di Tengah Fungsi (`Snap-to-Function`)

Gate #3 mencegah `fb_read_slices` memotong badan fungsi tepat di tengah saat mendekati batas byte respons.

- **Titik Pemanggilan ([composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L821-L905))**:
  - Saat output melebihi `item_limit` atau `max_bytes - used_bytes`, `fb_read_slices` memotong pada batas baris utuh hingga `last_kept_line`.
  - Jika tidak berlanjut ke request sibling lain (`not will_continue_siblings`), ia memanggil [`snap_end_line_to_function`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L953-L992) dengan `slack_bytes=SNAP_FUNCTION_SLACK_BYTES` (`1536` byte pada [edit_guards.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L32)).
- **Deteksi Batas Akhir Fungsi (`snap_end_line_to_function`)**:
  - **File Python** (`ext in PYTHON_SOURCE_SUFFIXES`): memanggil [`_python_function_spans`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L891-L916) (di-cache di `_PY_FUNC_SPANS_CACHE` berdasar `_file_sig`, max 256 entry). Fungsi mem-parse AST untuk `ast.FunctionDef` dan `ast.AsyncFunctionDef`, mengurutkan `(lineno, end_lineno, name)` dari rentang tersempit (`(e - s, s)`), lalu mengambil fungsi pertama yang memenuhi `s <= cut_line < e`.
  - **Bahasa Berbasis Kurung Kurawal** (`ext in _BRACE_LANG_EXTS`: `.js`, `.ts`, `.go`, `.rs`, `.c`, `.cpp`, `.java`, `.cs`, dll.): memanggil [`_brace_function_span`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/edit_guards.py#L919-L950). Ia memindai maksimal 80 baris ke atas dari `cut_line - 1` mencari header fungsi yang cocok dengan `_BRACE_FN_HDR_RE`, lalu memindai ke bawah hingga maksimal `cut_line + 120` sambil menghitung kedalaman `{` dan `}` sampai `saw_open and depth <= 0` di baris `end_ln > cut_line`.
- **Verifikasi Slack & Pembaruan Kredit**:
  - `target_end = min(fn_end, requested_end, total)`.
  - Fungsi menghitung akumulasi byte baris `cut_line + 1` sampai `target_end` (format `"{idx}: {line}\n"`). Jika total melebihi `slack_bytes` (`1536` B), snap dibatalkan (`return None`).
  - Jika muat dalam slack, `fb_read_slices` menambahkan baris ekstra tersebut, memperlonggar `effective_max_bytes` paling banyak `+ SNAP_FUNCTION_SLACK_BYTES`, lalu memanggil `tracker.record_raw(..., partial_cutoff=None if snapped_complete else last_kept_line)` ([composite_tools.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L864-L870)). Jika `snapped_complete` (`snapped_end >= r_end`), ditambahkan catatan `[snapped to end of '<fn_name>' at L<last_kept_line>]` tanpa penanda `[PARTIAL]`.