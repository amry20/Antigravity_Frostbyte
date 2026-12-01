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
