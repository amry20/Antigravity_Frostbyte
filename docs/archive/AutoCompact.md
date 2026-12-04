# Laporan Uji Live Auto-Compact V2

Tanggal: 2026-12-01  
Sumber data: `%LOCALAPPDATA%\frostbyte\mitm\` (`shaping_config.json`, `compact_epochs.json`, `ledger.jsonl`, `usage.jsonl`)

## Ringkasan Hasil
Auto-Compact V2 terpicu secara *live* sesuai ekspektasi dengan **0 error protokol**, memangkas payload riwayat sebesar **98.7%**, dan mempertahankan *prompt cache hit* di kisaran **~88–90%** pada turn-turn berikutnya.

## Konfigurasi Aktif
Dari `shaping_config.json`:
- `auto_compact`: `True`
- `compact_min_messages`: `80`
- `compact_min_chars`: `280000`
- `compact_summary_budget`: `12000`
- `adaptive_thinking`: `False` (`routine_thinking_level`: `LOW`, `routine_thinking_budget`: `1024`, `thinking_budget_cap`: `0`, `max_output_tokens_cap`: `32768`)

## Fakta Terverifikasi

### 1. Pemangkasan Payload & Eliminasi `thoughtSignature` Lama
- **Epoch aktif (`compact_epochs.json`)**: `1` epoch tersimpan pada `2026-12-01T04:57:07Z` (`m=151`, `compact_boundary=150`).
- **Ukuran mentah sebelum compact**: `763,307 chars`, termasuk `193,916 chars` dari `73` `thoughtSignature` (~25.4% dari total payload riwayat).
- **Ukuran hasil compact**: `9,953 chars` (**reduksi 98.7%**, menghemat ~188k token mentah).

### 2. Stabilitas Protokol
- **18/18** request terbaru (`>= 2026-12-01T04:50:00Z`) mengembalikan status **HTTP 200** (`non-200=0`).
- Tidak ada error validasi `thoughtSignature` ataupun `functionCall` pada turn aktif maupun pasca-compaction.

### 3. Performa Prompt & Cache (5 Turn Utama Pasca-Compact)

| Waktu (UTC) | Msg | `prompt_tokens` | `cached_tokens` | Cache Hit | Catatan |
|---|---:|---:|---:|---:|---|
| `04:57:07Z` | 151 | 19,423 | 15,999 | **82.4%** | Epoch baru terbentuk; cache `systemInstruction` + `tools` tetap utuh |
| `04:57:34Z` | 153 | 19,691 | 17,374 | **88.2%** | Pasangan summary epoch mulai masuk cache |
| `04:57:50Z` | 155 | 21,928 | 19,692 | **89.8%** | Ekor pasca-epoch ikut ter-cache |
| `04:58:03Z` | 157 | 21,754 | 15,999 | **73.5%** | Turun sementara saat `tail` meringkas output `run_command` (`4,119 → 545` chars) |
| `04:58:13Z` | 159 | 24,301 | 21,755 | **89.5%** | Cache langsung pulih penuh pada turn berikutnya |

## Catatan & Rekomendasi (Inferensi)
- Pada `04:58:03Z`, mekanisme *eager tail rewrite* (`_apply_tail_eager_responses`) meringkas 1 output `run_command` di ekor pasca-epoch (`4,119 → 545` chars, hemat ~893 token). Hal ini sempat menggugurkan ~3,693 token cache ekor yang baru terbentuk sebelum langsung ter-cache ulang di `04:58:13Z`.
- Secara fungsional aman dan tidak memicu error, namun layak dipantau pada sesi panjang: jika pola *cache drop* kecil akibat *tail rewrite* sering muncul pada ekor yang masih pendek, menaikkan ambang ukuran atau umur pesan untuk *tail rewrite* pasca-epoch dapat menjaga cache hit tetap konsisten di ~89%+.

## Investigasi dan perbaikan setelah laporan live

Pemeriksaan source dan replay sintetis menemukan dua celah. Angka live di bagian sebelumnya berasal dari versi **sebelum** perbaikan ini. File log live yang menjadi sumber angka tersebut tidak tersedia di host pemeriksaan, sehingga angka itu tidak diverifikasi ulang.

### Temuan 1: epoch dapat memotong turn tool yang belum selesai

**Reproduksi:** Setelah beberapa turn lengkap, replay menambahkan `functionCall`, `functionResponse`, lalu *user text* baru **tanpa** jawaban final model. Versi lama menghasilkan `compacted=True` dan mengganti siklus tool tersebut dengan pasangan summary. Replay kedua dengan ID respons yang tidak cocok juga dapat melewati pemeriksaan lama.

**Akar masalah:** `_apply_epoch_compaction()` hanya memanggil `is_fresh_user_text_turn(contents[-1])`. Pesan terakhir yang bersih tidak membuktikan bahwa turn sebelumnya sudah selesai atau semua panggilan tool dalam prefiks punya respons yang cocok.

**Perbaikan:** `is_complete_compaction_boundary()` sekarang mewajibkan pesan sebelum permintaan user baru berupa jawaban final model tanpa `functionCall`/`functionResponse`. Fungsi ini memeriksa seluruh prefiks yang hendak dipotong: setiap respons harus cocok dengan panggilan terdahulu berdasarkan ID jika tersedia, atau nama dan urutan jika tidak ada ID. Jika pemeriksaan gagal, Auto-Compact tidak membuat epoch baru dan jalur peringkasan lama tetap berjalan.

### Temuan 2: anchor dan hasil terbaru hilang saat anggaran penuh

**Reproduksi:** Summary sintetis berisi 100 file yang ditulis dengan anggaran 12.000 karakter. Hanya 24 anchor pertama masuk; anchor `src/file_099.py` yang paling baru hilang dari bagian file. Penyebab sama dapat menjatuhkan hasil command dan permintaan user terbaru saat anggaran bagiannya habis.

**Akar masalah:** `_pack_section()` berhenti saat anggaran penuh, sedangkan daftar yang diberikan berurutan dari lama ke baru.

**Perbaikan:** `build_compaction_pair()` sekarang mengurutkan permintaan user, anchor file, dan hasil command dari yang terbaru sebelum pengemasan. Permintaan pertama tetap ditempatkan setelah permintaan terbaru sebagai konteks awal jika anggaran cukup.

### Verifikasi dan batas

- `uv run --no-project --python 3.11 --with pytest python -m pytest tests -q`: **73 passed**.
- Python 3.11 `compileall -q src tools tests`: lulus.
- `git diff --check`: bersih.
- Tes regresi mencakup turn tanpa jawaban final, panggilan tanpa respons, ID respons yang salah, serta permintaan user, anchor file, dan hasil command terbaru saat anggaran penuh.

Belum ada uji live setelah patch. Ukur kembali `cached_tokens`, `uncached_tokens`, latensi, error HTTP, dan pembacaan ulang file pada sesi panjang. HTTP 200 saja tidak membuktikan seluruh *thought* historis tetap dipakai; Google menjelaskan bahwa perubahan turn lama dapat membuat *thought* yang tidak cocok diabaikan tanpa error: <https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/thinking/thought-signatures>.
