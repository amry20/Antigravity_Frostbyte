# Rencana Optimasi Summarizer MITM (V1/V2) — AntigravityFrostByte

> Status: **REV.2 — sudah direview developer (feedback 4 poin, terintegrasi di bawah)**
> Penulis: QwenWork (sesi 2026-12-01). Dasar: hasil pengukuran live 2026-11-30.
> Review: developer agent (rev.2: template-dedup pipeline, budget per-jenis-tool, sync status repo, harness benchmark)
> File terkait: `src/frostbyte/mitm_summarizer.py`, `tools/mitm/frostbyte_mitm_addon.py`, `tests/test_mitm_summarizer.py`, `tools/analyze_transcript.py`

## 1. Konteks & baseline terukur

- MITM summarizer sudah LIVE di Antigravity (ledger `%LOCALAPPDATA%\frostbyte\mitm\ledger.jsonl`).
- Hasil live 2026-11-30 (sesi chat nyata):
  - Fresh rewrite: 216.671 → 101.712 chars (**−53%**)
  - Boundary extension: 23.862 → 16.929 chars
  - Frozen hits: prefix byte-identical antar request → cache tetap aman
  - Total segmen: 367.351 → 130.946 chars (**−64%**)
- Kondisi sekarang: `mitm_summarizer.py` sudah punya frozen prefix untuk n < 3, `FrozenPrefixStore` berbasis hash konten mentah, payload compact, dan **budget per-jenis-tool** (`DEFAULT_READ_RESPONSE_BUDGET = 900` untuk `read_file`/`view_file`/`sqz_read_file`/`get_code_snippet` vs 400 untuk tool lain). Repo sudah ber-commit di master/origin/main (catatan lama "0 commit" kedaluwarsa).
- Batasan mutlak (jangan dilanggar oleh optimasi apa pun):
  1. **Prefix stability** — hasil rewrite untuk segmen ber-hash tertentu HARUS deterministik & byte-identical. Sumber acak (random seed tanpa fix, waktu, urutan dict non-deterministik) dilarang.
  2. **Protokol Gemini**: `functionCall` + `thoughtSignature` verbatim; pasangan call/response utuh.
  3. **Latensi proxy path** < 50ms per request.
  4. Fail-open: error di summarizer = lewat body asli.

## 2. Kenapa perlu naik kelas

Isi utama history = `GENERIC`/tool results (≈57% massa, dari `tools/analyze_transcript.py`).
Metode head/tail saat ini membuang bagian tengah buta — sinyal penting di tengah tool output
bisa hilang, dan baris repetitif yang "beda 1 angka" lolos dari dedup.
Target susut **70–80% hanya untuk kategori log/test/JSON/teks panjang** (kategori dominan
massa). Tool baca kode (`read_file` dst., budget 900) **tidak** dipukul rata ke target itu —
pemotongan terlalu agresif di sana justru memicu re-read (regresi net-token).

## 3. V1 — Template dedup + TF/signal scoring + MMR (PRIORITAS)

**Pendekatan (rev.2 — TextRank graph dihapus):** review developer benar bahwa TextRank
pairwise O(n²) pada ~2000 baris (~2 juta pasangan) di pure Python berisiko melewati 50ms,
apalagi multi `functionResponse` per request. Pipeline pengganti, semua O(n·K):

### Desain
1. **Template dedup dulu**: normalisasi angka/timestamp/UUID/hex → baris repetitif yang
   "beda 1 angka" terlipat deterministik jadi 1 baris representatif + `[×N]`.
   Ini menyerang dedup miss terbesar dan mengerucutkan input sejak awal.
2. Kandidat = baris unik hasil dedup dari text & `functionResponse` di segmen HEAD (luar tail).
3. Skor pada **top-K kandidat saja (K ≤ 150–200)**:
   - TF sederhana + bonus pola sinyal: error, exit code, angka hasil test, path file.
   - MMR (λ=0.7) memilih baris skor tinggi yang tidak saling redundan.
   - (TextRank graph = hanya opsional eksperimen di K kecil, bukan jalur utama.)
4. Output: N baris terpilih (N proporsional budget; 25% chars untuk kategori log,
   budget 900 tetap untuk kategori read), diurut **sesuai posisi asli**, digabung header
   `[frostbyte: condensed N→M bytes, kept K key lines]`.
3. Output: N kalimat terpilih (N proporsional budget, mis. 25% chars), diurut **sesuai
   posisi asli** (jaga koherensi kronologis), digabung dengan header metadata
   `[frostbyte: condensed N→M bytes, kept K key lines]`.
4. **Deterministik**: sort ties by (score, posisi) — tidak ada tie-break acak.
5. Tetap di modul `mitm_summarizer.py` sebagai fungsi murni `select_key_lines(text, budget) -> list[str]`
   supaya unit-testable tanpa proxy.

### Task list
- [x] Tulis `select_key_lines()` (pipeline template-dedup → top-K → TF/signal + MMR)
      + unit test (input sintetis: log pytest, noise repetitif "beda 1 angka", output JSON
      panjang; assert: sinyal `ANSWER:/ERROR/exit code` terpilih, dedup `[×N]` benar,
      determinisme 2x run = output identik, latensi < 50ms untuk 2000 baris).
- [x] **Tulis harness benchmark replay** (`tools/bench_mitm.py`, baru — review developer
      benar: `analyze_transcript.py` hanya komposisi, belum mengukur susut/latency):
      replay `transcript.jsonl` sesi nyata → konstruksi contents per PLANNER step →
      jalankan `PrefixRewriter.apply()` baseline vs V1 → laporkan % susut per kategori
      tool + p50/p95 latency per request.
- [x] Integrasikan ke jalur ringkas `functionResponse` (ganti truncate head/tail untuk
      pesan di luar tail). Pertahankan budget 900 untuk kategori read-code.
- [ ] Uji live 30+ turn di Antigravity → cek ledger + `cache_read_tokens` di transcript
      baru tetap tinggi (bukti cache tidak rusak).
- [x] Regression: `python -m pytest tests -q` (semua pass + test baru).

### Risk & mitigasi
- Input aneh (baris sangat panjang / non-teks) → chunk + fallback head/tail lama.
- Kualitas seleksi di log repetitif → template dedup + MMR + skoring pola sinyal menutup ini.
- Upgrade algoritma mid-sesi → key `FrozenPrefixStore` berbasis hash konten **mentah**,
  jadi entry lama tetap utuh; hanya segmen baru yang pakai V1 — tidak ada cache miss
  massal. Tetap catat di changelog.

## 4. V2 — opsional: library `lede` (yonk-labs/lede)

- Extractive summarizer deterministik, zero-dependency Python — sejalan filosofi kita.
- Dipakai HANYA jika hasil V1 < target di benchmark. Integrasi: vendoring atau
  `pip install lede`; wrap di `select_key_lines()` sebagai backend alternatif.
- Syarat: tetap deterministik, tetap <50ms, tetap pure-Python.

## 5. Ditolak / dijauhkan

- **LLMLingua (microsoft)** — pakai small language model: bukan deterministik murni,
  latensi detik-an, dan berat di proxy path. Tidak untuk jalur MITM. (Boleh jadi
  eksperimen Level-2 offline di frostbyte hook sesuai PLAN.md fase 3 — lain jalur.)
- Statistik naif (word freq threshold) — terlalu lossy.
- Random sampling / time-based selection — merusak prefix stability.

## 6. Urutan eksekusi yang disarankan

1. Tulis `tools/bench_mitm.py` (harness replay) dulu — baseline terukur sebelum perubahan apa pun.
2. Unit `select_key_lines()` + test (tanpa menyentuh addon).
3. Benchmark offline vs transcript `2f9cfb0d` (read-only) → go/no-go angka.
4. Baru integrasikan ke addon + uji live.
5. Commit per langkah (repo sudah di git — commit granular supaya mudah di-review).

## 7. Kriteria terima (definition of done)

- Susut ≥70% **pada kategori log/test/JSON/teks panjang** di benchmark offline + uji live
  (kategori read-code dinilai terpisah: tidak boleh memicu indikasi re-read).
- Semua sinyal uji (`ANSWER`, error, exit code) preserved di test.
- 2x run = byte-identical output (determinisme).
- Latensi p95 proxy path < 50ms (dibuktikan harness `bench_mitm.py`, bukan asumsi).
- Cache: entry ledger `extended:false` tetap dominan; `cache_read_tokens` sesi live
  tidak anjlok dibanding baseline `2f9cfb0d`.

## 8. V1.5 — Kondensasi `functionCall.args` Tanpa `thoughtSignature`

- **Batas protokol**: hanya `functionCall` tanpa `thoughtSignature` (baik di level part
  maupun di dalam `functionCall`/`args`) yang boleh dimodifikasi; part bertanda
  `thoughtSignature` wajib dikembalikan verbatim agar bebas HTTP 400.
- **Semantic anchor deterministik**: setiap argumen yang dipangkas harus diganti stub
  murni deterministik (tanpa waktu/random) berisi path (jika ada), jumlah baris, ukuran
  byte asli, dan `sha256:` 8-hex (`[frostbyte: condensed path=<name> <N>L/<B>B sha256:<h8>]`)
  ditambah cuplikan head/key-lines agar model tahu konten diringkas dan tidak menganggapnya
  isi file utuh.
- **Rollout 3-tier bertahap (`FROSTBYTE_MITM_CALL_ARG_TIER`)**:
  1. `safe`: `code`, `plan`, `CommandLine`, `Prompt`, `Brief`, `script`, `query`, `message`.
  2. `content` *(default)*: + `write_file.Content` / `content` dengan semantic anchor (`budget=400`).
  3. `all` *(opt-in)*: + `edit_file.Target` / `Replacement` (`budget=400`), diaktifkan hanya
     jika `re-read rate` terbukti tetap sehat.
- **DoD tambahan (`re-read rate`)**: `measure_reread_rate(contents)` tidak boleh menunjukkan
  lonjakan signifikan `read_file`/`view_file`/`sqz_read_file` pada file yang sebelumnya
  sudah ditulis/diedit. Key `FrozenPrefixStore` tetap berbasis hash konten mentah sehingga
  entry lama tetap utuh tanpa cache miss massal.
