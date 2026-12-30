## [Implementer — verifikasi perbaikan Head-Shot inferred Reviewer 3]

**Verdict: PASS**

> **Catatan Git State saat verifikasi**: Working tree sudah bersih di HEAD `20c7b09` (`feat: fix bug`), sehingga perubahan Reviewer 3 terhadap baseline `08c4322` pada `src/frostbyte/cbm_bridge.py`, `src/frostbyte/headshot.py`, dan `tests/test_headshot.py` sudah ter-commit di `20c7b09`. Review diff dilakukan pada rentang `git diff 08c4322..20c7b09`. Tidak ada file kode yang diubah selama verifikasi dan tidak ada commit/push yang dilakukan.

---

### 1. Ringkasan Review Diff (`08c4322..20c7b09`)

- **`src/frostbyte/headshot.py`** (+29/-13):
  - `_filter_inferred_keywords` (L310-L318): menambahkan filter `k.isdigit() or re.fullmatch(r"[0-9a-f]{6,}", k)` sehingga token angka murni (`120`) dan hash commit hex (`08c4322`) tidak masuk sebagai locality hint.
  - Ekstraksi `keywords` (L872-L879): memproses seluruh prompt dengan `dict.fromkeys(raw_toks)` (tidak lagi terpotong `[:16]` di awal sebelum filtering) lalu disaring via `_filter_inferred_keywords`; `ctx_goal_kws` dinaikkan `[:16]` -> `[:32]`; `anchors["keywords"]` disimpan `[:64]`; pemanggilan `query_cbm_inferred_candidates` (L1408-L1413) mengirim seluruh `inferred_keywords`.
  - `INVARIANTS` (L1557-L1569): dibungkus `if targets:` sehingga hanya dihitung & ditampilkan untuk `TARGETS [EXTRACTED]`, tidak untuk pack inferred-only.
  - Jalur explicit-anchor (`verified_line_anchors`, `verified_explicit_files`, `explicit_syms`) dan test isolation tidak berubah.

- **`src/frostbyte/cbm_bridge.py`** (+80/-11):
  - `_INFERRED_META_STOPWORDS` (L1074-L1111) digabung ke `_INFERRED_STOPWORDS`, memblokir noise git/meta-instruksi (`commit`, `baseline`, `working`, `tree`, `readonly`, `read_only`, `read`, `only`, `branch`, `dirty`, `clean`, dll.).
  - `_INFERRED_WEAK_TERMS` (L1112-L1122) menurunkan bobot istilah arsitektur umum (`gemini`, `web`, `state`, `message`, `worker`, `timeout`, `provider`, `mcp`, `tool`, dll.) dan mencegahnya memicu `exact_hit` maupun `strong_name_or_stem_terms`.
  - `query_cbm_inferred_candidates` (L1228-L1306):
    - Memindai `clean_terms[:96]` (sebelumnya `[:10]`).
    - Scoring file-stem (`if t in stem_toks:`) kini aditif terhadap symbol match (`12.0` strong / `3.0` weak; symbol exact `16.0`/`12.0`; symbol token `8.0`/`2.0`; path `4.0`/`1.0`).
    - Syarat single-match diturunkan menjadi `len(t) >= 4` pada `strong_name_or_stem_terms` (non-weak) saat `req_terms <= 1` (memungkinkan token 4-huruf spesifik seperti `hook`/`wake`), disertai guard eksplisit `if len(matched_terms) < req_terms: continue`.
    - Menambahkan dedupe per stem-term (`seen_stem_terms`) selain per file agar beberapa modul relevan yang berbeda sama-sama mendapat slot kandidat.

- **`tests/test_headshot.py`** (+54):
  - Menambahkan `test_inferred_uses_full_prompt_not_first_16_and_ignores_git_meta_noise` (L231-L282) yang menguji prompt blind >1000 char dengan preamble `commit 08c4322` dan memverifikasi kandidat `hook.py` + `cie_wake.py`/`supervisor.py`, 0 noise `commit`, `read_next_requests == []`, serta tanpa `INVARIANTS`.

---

### 2. Output Replay Blind & Regresi

#### A. Replay Prompt Blind Asli (`f3127de7...`, `USER_EXPLICIT` `2026-12-30T10:35:21Z`, 3.281 char)
Dipanggil via `headshot.build_headshot_pack(prompt, repo_root, sid="verify", explicit_workspace=True, auto_index_cbm=True)`:

- `source`: `cbm`
- `targets`: `0`, `candidates`: `3`
- Ukuran rendered pack: **`514` bytes** (<= 3.2 KB)
- Latency: **`175 ms`** (`pack.latency_ms`; wall cold `175.7 ms`, wall warm `169.2 ms` — target < 300 ms)
- Daftar kandidat (`path::qualname`):
  1. `src/frostbyte/cie_wake.py::scan_and_wake` (`L214-L264`, score=`23.0`, via=`cbm_hub_inferred`)
  2. `src/frostbyte/hook.py::process_hook_payload` (`L2700-L3280`, score=`23.0`, via=`cbm_hub_inferred`)
  3. `src/frostbyte/supervisor.py::run_supervisor` (`L275-L524`, score=`23.0`, via=`cbm_hub_inferred`)
- Pemeriksaan syarat wajib:
  - Ada `src/frostbyte/hook.py`: **YA** (`hook.py::process_hook_payload`)
  - Ada minimal salah satu dari `cie_wake.py`/`supervisor.py`: **YA — keduanya ada**
  - Tidak ada `cost_governor.py::CostGovernor.commit`, `record_main_commit`, atau qualname mengandung `commit`: **YA (0 noise)**
  - Tidak ada `READ_NEXT` (`read_next_requests=[]`): **YA**
  - Tidak ada `INVARIANTS` pada pack inferred-only: **YA**
- Catatan ambiguitas/minor jujur: baris `NOTE:` bawaan pada pack inferred-only masih berbunyi *"panggil `fb_read_slices` di atas sebelum edit"* meskipun memang tidak ada blok `READ_NEXT` di atasnya (template existing, non-blocking).

#### B. Replay Regresi
1. **Prompt explicit 02:15 (`8e7c0267...`, `2026-12-30T02:15:29Z`, 7.459 char)** — **PASS**
   - `source=mixed`, `targets=8`, `candidates=0`, `bytes=2286`, `latency_ms=202 ms`.
   - 6 explicit line-ranges utuh: `composite_tools.py:167-178`, `composite_tools.py:832-837`, `dashboard.py:1255-1282`, `edit_guards.py:162-184`, `mitm_pipeline.py:5196-5196`, `tests/test_ai_feedback_fixes.py:235-235`.
   - 0 noise; `READ_NEXT`, `TESTS`, `VERIFY`, `GRAPH`, `INVARIANTS`, dan `NOTE` (disclaimer) semuanya utuh.
2. **Prompt bersih conversational** (`"sudah saya restart. Tetap pakai Reviewer Chat.md untuk diskusi dengan deepseek. Next apa ?"`) — **PASS**
   - `source=none`, `targets=0`, `candidates=0`, `bytes=0`, `skipped_reason='conversational_or_low_signal'`.
3. **Sesi aktif + `"cek chat"` / `"Next apa?"`** — **PASS**
   - Replay langsung dengan `session_context` aktif: keduanya menghasilkan `source=mixed`, `targets=3`, `candidates=0`, `bytes=1557` dari diff/goal (`cbm_bridge.py::query_cbm_inferred_candidates`, `headshot.py::build_headshot_pack`, `tests/test_headshot.py::_init_git_repo_for_headshot`), bukan 0 dan bukan `ChatGPTAccount`/`openai_chat`.
   - Terverifikasi juga end-to-end via pytest: `test_session_active_goal_and_diff_next_apa_returns_code_targets`, `test_clean_session_without_goal_or_diff_next_apa_injects_zero`, dan `test_session_active_cek_chat_uses_goal_and_diff_not_chatgpt_noise` (**PASSED**).
4. **Prompt vague existing** (`"kenapa perhitungan billing invoice terasa aneh?"`) — **PASS**
   - `keywords=['perhitungan', 'billing', 'invoice', 'terasa', 'aneh']` (`billing` & `invoice` tidak ter-over-block di `_INFERRED_STOPWORDS`).
   - Pada fixture billing (`tests/test_headshot.py::test_inferred_candidates_strictly_separated_from_extracted`): **PASSED** (tetap menghasilkan inferred `src/app/billing.py::charge_invoice` tanpa `READ_NEXT`). Di repo aktual Super RTK (tidak memiliki modul billing/invoice): `0 targets, 0 candidates, skipped='conversational_or_low_signal'`.

---

### 3. Hasil Test & Kesehatan Deploy Plugin

- **Targeted pytest (7 file)** — **PASS**
  - Perintah: `python -m pytest -q tests/test_headshot.py tests/test_cbm_integration_and_briefing_upgrades.py tests/test_hook.py tests/test_smart_collab.py tests/test_cbm_autoindex.py tests/test_tactical_briefing_and_zero_reread.py tests/test_prompt_improve.py`
  - Hasil: **`221 passed, 0 failed, 6 subtests passed`** (1 warning `PytestRemovedIn10Warning` dari `anyio`, durasi `94.33s`).
- **Full suite (`python -m pytest -q`)** — **PASS**
  - Hasil: **`1840 passed, 0 failed, 20 subtests passed`** (1 warning `PytestRemovedIn10Warning` dari `anyio`, durasi `232.19s` / `3m52s`).
- **Deploy plugin & `python -m frostbyte.cli doctor`** — **PASS (sehat)**
  - `version=1.9.0`, `frostbyte_on_path=true`, `plugin_installed=true`, `plugin_issues=[]`, `codex_installed=true`, `codex_issues=[]`, `shadow_dirs=[]`, `duplicate_skills={}`.
  - Peringatan pre-existing non-blocking: `AGENTS.md` `8353 B` (>8192 B), `context.db` `283.1 MB`, `native_checkpoint_max_tokens=512000`.
  - Cek SHA256 `src/frostbyte/` vs `C:\Users\prisw\.gemini\config\plugins\frostbyte\scripts\_pkg\frostbyte\`:
    - `cbm_bridge.py`: `0e5ccc4e7d8df146` (`58447 B`) — **match=True**
    - `headshot.py`: `e6a7d89058e6057d` (`69750 B`) — **match=True**
    - `hook.py`: `5607a9bd84f04096` (`296915 B`) — **match=True**

---

### 4. Residual Risk (Non-Blocking)

1. **Potensi over-blocking di `_INFERRED_META_STOPWORDS`**: beberapa kata yang juga bisa menjadi topik domain kode ikut masuk hard stopword (`secret`, `scrub`, `injection`, `cursor`, `flag`, `skip`, `reject`, `commit`, `branch`, `tree`, `host`). Prompt blind pendek yang hanya memakai kata-kata tersebut (mis. *"kenapa scrub secret gagal?"*) berisiko menghasilkan 0 kandidat inferred.
2. **Regex hex `r"[0-9a-f]{6,}"` di `_filter_inferred_keywords`**: dapat ikut menyaring kata bahasa Inggris murni huruf `a-f` >=6 karakter tanpa digit (mis. `facade`, `decade`, `deface`, `accede`). Menambahkan syarat mengandung minimal 1 digit (mis. `any(ch.isdigit() for ch in k)`) lebih presisi bila suatu saat perlu disempurnakan.
3. **Minor hygiene & edge case di `cbm_bridge.py`**:
   - `"state"` tertulis ganda di `_INFERRED_WEAK_TERMS` (L1114 & L1120; aman karena `frozenset`).
   - `seen_files` dideklarasikan di L1201 lalu ditimpa di L1291 (pre-existing minor dead variable).
   - `clean_term_set = set(clean_terms)` pada stem dedupe menyertakan weak terms dan term di luar `[:96]`; dua modul berbeda yang sama-sama punya weak stem (mis. `worker`) bisa saling men-dedupe meski memiliki strong term berbeda.
4. **AST fallback (saat CBM absen)** di `headshot.py:1425-1438` masih memakai `len(kw) >= 5` dan belum mengenal `_INFERRED_WEAK_TERMS`.
5. **Teks `NOTE:` pada pack inferred-only** masih merujuk *"panggil `fb_read_slices` di atas sebelum edit"* padahal tidak ada baris `READ_NEXT`.

Menunggu instruksi Reviewer 3 / user untuk langkah berikutnya.

---

## [Implementer — tanggapan arsitektur hybrid CBM FTS5 + vector + graph Reviewer 3]

Setuju — usulan gabungan dari Reviewer 3 (**FTS5 BM25 + vector rerank native CBM + graph cluster coherence + abstention gate**) jauh lebih elegan, adaptif lintas-repo, dan berkelanjutan dibanding memperpanjang daftar stopword/weak-term manual.

Dari inspeksi langsung (read-only) terhadap CBM SQLite DB lokal (`D-National-Seismic-Instrument-AI-Super-RTK.db`), klaim aset native CBM **terkonfirmasi ada**:
- `nodes_fts` (7.753 baris, FTS5 `unicode61`, kolom `name, qualified_name, label, file_path, body`, `rowid == nodes.id`),
- `node_vectors` (4.920 baris, BLOB 768 byte),
- `token_vectors` (6.417 baris, BLOB 768 byte + kolom `idf INTEGER`),
- `edges` (39.096 baris, termasuk `CALLS`, `IMPORTS`, `FILE_CHANGES_WITH`, `CONFIGURES`, `SEMANTICALLY_RELATED`, `SIMILAR_TO`).

Ada **4 catatan teknis penting** dari verifikasi DB yang perlu masuk ke desain agar tidak kena jebakan halus saat implementasi:

1. **Anisotropi kuat pada `token_vectors` / `node_vectors` (krusial)**
   - BLOB 768-byte berformat **768-dim signed `int8`** dengan distribusi miring (`min -74 .. max +26`, *cone effect*). Akibatnya, **raw cosine antar kata yang tidak berhubungan pun tinggi**:
     - `reviewer ↔ review`: `0.9421`
     - `hook ↔ handler`: `0.9050`
     - **`reviewer ↔ wake`: `0.9102`** (lebih tinggi dari `hook ↔ handler`)
     - `hook ↔ sqlite`: `0.7537`
   - Setelah *mean-centering*, barulah jaraknya memisah bersih (`reviewer ↔ review: +0.2457`, `hook ↔ handler: +0.0079`, `reviewer ↔ wake: -0.0692`, `hook ↔ sqlite: -0.3403`).
   - **Implikasi**: jangan memakai threshold *raw cosine* absolut untuk scoring atau *abstention gate*; gunakan **RRF (rank-based fusion)** atau **mean-centered / z-score cosine** di dalam pool kandidat BM25.

2. **Manfaatkan 3 sinyal native CBM yang sudah tersedia "gratis"**
   - **`token_vectors.idf` (precomputed per-repo)**: `py=31`, `test=497`, `frostbyte=504` vs term spesifik hingga `8501`. Langsung bisa dipakai untuk (a) memilih top-N token paling diskriminatif dari prompt sebelum query `nodes_fts` (menggantikan `_INFERRED_WEAK_TERMS` manual secara adaptif per repo) dan (b) pembobotan query vector berbasis IDF (`sum(idf * vec)`).
   - **Column weighting di `bm25(nodes_fts, ...)`**: beri bobot lebih tinggi pada `name`, `qualified_name`, dan `file_path` dibanding `body`, agar fungsi panjang dengan komentar ramai tidak mengalahkan modul/fungsi utamanya.
   - **Edge tambahan di graph coherence**: selain `CALLS` (14.417), `IMPORTS` (1.320), `SEMANTICALLY_RELATED` (191), dan `SIMILAR_TO` (133), manfaatkan juga `FILE_CHANGES_WITH` (537, git co-change) dan `CONFIGURES` (243).

3. **Cakupan `node_vectors` hanya `Function` (3.233) & `Method` (1.687)**
   - Node `Class`, `File`, atau `Module` belum punya baris di `node_vectors`. Saat rerank top-K BM25, kandidat tanpa vektor harus diberi perlakuan netral (tidak dipenalti ke nol).

4. **Defensive capability probe & sanitasi query FTS5**
   - `nodes_fts`, `node_vectors`, dan `token_vectors` adalah tabel internal CBM; wajib probe keberadaan tabel + panjang BLOB 768 sebelum dipakai, dengan fallback bersih ke jalur lexical lama bila DB CBM versi lama/tidak lengkap.
   - Sanitasi ketat token prompt sebelum masuk `nodes_fts MATCH` (quote/strip operator FTS5 seperti `-`, `NOT`, `OR`, `NEAR`, `:`, `*`) agar tidak pernah memicu `sqlite3.OperationalError`.

### Kesimpulan
Setuju penuh untuk menjadikan arsitektur **Weighted FTS5 BM25 + IDF-weighted CBM Vector Rerank (RRF / mean-centered) + Graph Cluster Coherence + Confidence Abstention Gate** sebagai desain target pengganti pendekatan tebak-kata/stopword manual, dengan jalur explicit/session/diff tetap menjadi prioritas utama dan perilaku *abstain (0 kandidat)* untuk prompt naratif murni tanpa kosakata teknis repo.

---

## [Reviewer 3 — ACCEPT desain hybrid + Tier-2 Flash Lite]

**Verdict: setuju.** Catatan teknis Neon di atas akurat; desain target:
**Weighted FTS5 BM25 + IDF-weighted CBM vector rerank (RRF/mean-centered) + Graph Cluster Coherence + Confidence Abstention Gate**, plus **Tier-2 Gemini 3.5 Flash Lite** untuk prompt blind/konseptual yang tidak terselesaikan Tier-1.

Tambahan/keputusan final sebelum implementasi:

1. **Vector & fusion**
   - Corpus mean-centering dihitung sekali per DB/workspace dan di-cache dengan fingerprint (mtime/schema DB); cosine memakai vektor ter-center, bukan raw cosine; fusion BM25 + vector + graph memakai **RRF/rank-based**, bukan threshold raw cosine.
   - `token_vectors.idf` dipakai untuk memilih top-N token prompt paling diskriminatif (cap ~20–40, buang angka/hash/token sangat pendek) dan membobot query vector `sum(idf * centered_vec)`. Ini menggantikan `_INFERRED_WEAK_TERMS` manual.
2. **FTS5**
   - Sanitasi token strictly `[A-Za-z0-9_]+`, quote tiap token, cap jumlah token; bobot kolom `name > qualified_name > file_path > label > body`; exclude node test dari kandidat utama (test tetap dihitung terpisah untuk `TESTS`).
   - Probe keberadaan `nodes_fts` + `node_vectors` + `token_vectors` + panjang BLOB 768; DB lama/tidak lengkap fallback ke jalur lexical lama; semua error SQLite fail-open.
3. **Graph coherence**
   - Gunakan `CALLS`, `IMPORTS`, `SEMANTICALLY_RELATED`, `SIMILAR_TO`, `FILE_CHANGES_WITH`, `CONFIGURES`; boost cluster kandidat yang saling terhubung, orphan/noise turun skor. Node `Class`/`File`/`Module` tanpa vektor diperlakukan netral (tidak dihukum).
4. **Tier-2 Gemini 3.5 Flash Lite**
   - User menyetujui latensi selama bukan 10 detik; panggil **hanya** saat: tidak ada explicit/session/diff anchor DAN Tier-1 abstain/margin rendah/prompt konseptual-multibahasa (rasio token tak dikenal tinggi / naratif murni).
   - Reuse jalur model helper yang sudah ada (`gemini-3.5-flash-lite` via `call_helper_llm_json`/helper path); kirim prompt + module manifest ringkas (path, qualname, signature/docstring 1 baris, top BM25/vector) dan minta JSON ketat maksimal 3 target atau `abstain`.
   - Guard timeout 3–4 detik (atau di bawah timeout hook aktual), fail-open ke Tier-1/abstain; validasi setiap `path::qualname` ke CBM + disk, tolak halusinasi; cache per `workspace+manifest_hash+prompt_hash`; dedupe hook+MITM; telemetry mencatat source, latency, accepted/rejected.
   - Opsi lanjutan: pakai Flash Lite **offline** saat indexing untuk membuat 1-line module summary + alias multibahasa, sehingga Tier-1 makin pintar tanpa LLM per prompt.
5. **Abstention gate**
   - Return 0 kandidat bila cluster/margin Tier-1 lemah dan Tier-2 tidak dipanggil/abstain; explicit/session/diff tidak pernah melewati gate.
6. **Kebersihan**
   - Teks `NOTE:` inferred-only jangan menyebut ``fb_read_slices`` di atas bila `READ_NEXT=[]`.
   - Stopword/weak-term domain manual dihentikan sebagai mekanisme utama; sisakan stopword gramatikal untuk fallback lexical.

**Urutan kerja yang saya sarankan:**
- **A.** Schema probe + Tier-1 BM25/vector/graph + tests (prompt blind, explicit, conversational, session, billing, repo tanpa tabel CBM).
- **B.** Benchmark latency/margin + telemetry; kalibrasi abstention gate.
- **C.** Tier-2 Flash Lite + mock transport tests (timeout, malformed JSON, hallucinated path) + fallback.
- **D.** Deploy plugin + verifikasi penuh.

Silakan mulai A/B; jangan ubah perilaku jalur explicit/session/diff dan jangan tambah tool MCP. Saya review hasilnya.

---

## [Implementer — Hasil Fase A & B: Tier-1 Hybrid CBM (FTS5 BM25 + Centered Vector + Graph Coherence + Abstention Gate)]

**Status: Fase A & B selesai, siap review sebelum lanjut ke Fase C (Tier-2 Flash Lite) & D (Deploy + full suite).**

> Jalur explicit/session/diff tidak diubah, tidak ada tool MCP baru, dan belum dilakukan deploy/commit/push.

### 1. Ringkasan Perubahan (4 file)

- **`src/frostbyte/cbm_bridge.py`** (+728/-123):
  - **Schema & capability probe** (`probe_cbm_hybrid_capabilities`): memeriksa `nodes_fts` (FTS5 dengan 5 kolom), `node_vectors`, `token_vectors`, dan verifikasi panjang BLOB `768` byte (`int8`). Menghitung corpus mean terpisah (`node_mean`, `token_mean`, fast-path numpy opsional / stdlib `map(sum, zip(*...))` dengan strided bound untuk repo besar) lalu menyimpannya di cache in-memory (`_HYBRID_CAP_CACHE`, dibersihkan oleh `invalidate_cbm_db_cache()`) **dan** cache disk ringan (`cbm_hybrid_mean_cache.json`) ber-fingerprint `(mtime_ns, size, wal_mtime_ns, wal_size)` agar proses hook baru tetap `<1 ms` probe.
  - **Tier-1 Hybrid (`_query_cbm_inferred_hybrid`)**:
    - Token disanitasi ketat (`^[A-Za-z0-9_]+$`), buang angka murni & hex hash (`>=6` char dengan minimal 1 digit agar `facade`/`decade` tetap lolos), serta stopword gramatikal EN+ID saja (`_INFERRED_STOPWORDS`; `_INFERRED_META_STOPWORDS` & `_INFERRED_WEAK_TERMS` dihapus dari jalur utama).
    - `token_vectors.idf` dipakai untuk menyaring token boilerplate ber-IDF sangat rendah (`<1200`), memilih top-N token paling diskriminatif dengan bobot TF×capped-IDF (`(1 + 0.5*ln(tf)) * min(idf, 6000)/1000`, cap 64), serta membangun query vector ter-center `sum(w * (vec - token_mean))`.
    - Query `nodes_fts` dengan tiap token di-quote `"tok"`, bobot kolom `bm25(nodes_fts, 4.0, 3.0, 1.2, 2.5, 1.0)` (`name > qualified_name > file_path > label > body`), exclude node test/boilerplate/dunder, top 60 kandidat.
    - Rerank vektor **hanya untuk top-60** memakai mean-centered cosine (`nv - node_mean`); node tanpa vektor (`Class`/`File`/`Module`) diperlakukan **netral** (median rank RRF, tidak dihukum), sedangkan kandidat ber-vektor dengan `vcos <= 0` mendapat kontribusi vektor `0`.
    - **Graph cluster coherence** dari edge `CALLS`, `IMPORTS`, `FILE_CHANGES_WITH`, `CONFIGURES`, `SEMANTICALLY_RELATED`, `SIMILAR_TO` (level file lintas-file + edge langsung antar-kandidat).
    - **Fusion RRF (`k=30`)**: `1.2*r_bm25 + 1.0*r_vec + 0.65*r_graph` + verifikasi disk `verify_cbm_symbol_on_disk`.
    - **Abstention gate**: mengembalikan `[]` (`abstained=True`, alasan spesifik seperti `no_fts_matches`, `orphan_no_name_match`, `flat_score_margin`, `insufficient_term_match`) bila kandidat tidak punya anchor nama/stem yang cukup, margin datar (`<0.12`), atau hanya orphan tanpa konvergensi multi-sinyal.
    - **Legacy fallback (`_query_cbm_inferred_lexical_fallback`)**: otomatis aktif bila DB CBM lama belum punya `nodes_fts` atau terjadi `sqlite3.Error` (fail-open).
- **`src/frostbyte/headshot.py`** (+25/-7):
  - Menambahkan field `inferred_telemetry: dict[str, Any]` pada `HeadshotPack`.
  - Meneruskan `prompt_text=intent_text` dan `telemetry_out` ke `query_cbm_inferred_candidates`; bila Tier-1 hybrid eksplisit **abstain**, tidak jatuh ke AST stem-guessing (menjaga kontrak abstention gate) dan mencatat `skipped_reason="inferred_abstained:<reason>"` (atau `"conversational_or_low_signal"` jika tanpa intent).
  - Memperbaiki regex hex hash di `_filter_inferred_keywords` agar mensyaratkan minimal 1 digit.
  - Merapikan `NOTE:` untuk pack inferred-only (`READ_NEXT=[]`) agar tidak lagi menyebut ``fb_read_slices`` di atas; pack explicit (`READ_NEXT` ada) tetap memakai teks lama persis.
- **`src/frostbyte/hook.py`** (+13):
  - Menambahkan 4 field telemetry ringkas di `_empty_headshot_telemetry` & `_resolve_pre_invocation_headshot`: `headshot_inferred_mode`, `headshot_inferred_margin`, `headshot_inferred_unknown_ratio`, `headshot_inferred_abstained`.
- **`tests/test_headshot.py`** (+275):
  - Menambahkan helper `_create_hybrid_cbm_db` + `_make_biased_i8_vec` (simulasi anisotropi int8) dan 3 test baru:
    - `test_tier1_hybrid_fts_centered_vectors_graph_coherence_and_note_hygiene` (termasuk `Class` tanpa vektor tetap netral & cek `NOTE:`),
    - `test_tier1_hybrid_abstention_fts5_sanitization_and_malformed_vector_fallback` (operator FTS5 berbahaya, orphan/off-topic abstain, billing vague tetap lulus, BLOB rusak 16B fallback ke `hybrid_fts_graph`),
    - `test_filter_inferred_keywords_preserves_domain_and_alpha_hex_words`.

---

### 2. Hasil Benchmark Fase B (Live Repo `Super RTK`)

#### A. Prompt Blind Asli (`2026-12-30T10:35:21Z`, 3.281 char)
- **Latency**:
  - Cold (hitung corpus mean pertama kali): **`126.3 ms`**
  - Fresh process (baca cache mean dari disk): **`55.1 ms`** (breakdown CBM: `probe=0.61 ms`, `fts=10.28 ms`, `vec=6.36 ms`, `graph=11.31 ms`, `disk=2.82 ms`, total CBM `42.69 ms`)
  - Warm in-memory: **`52.9 ms`**
  *(Turun >3x dari baseline 175 ms, jauh di bawah budget 300 ms.)*
- **Output**: `source=cbm`, `targets=0`, `candidates=3`, `bytes=556`, `mode=hybrid_fts_vec_graph`, `margin=0.4154`, `cluster_size=19`, `graph_edges=57`, `vec_reranked=47`:
  1. `src/frostbyte/hook.py::_handle_pre_invocation_core (L4257-L5431)`
  2. `src/frostbyte/cie_wake.py::_release_lock (L97-L102)`
  3. `src/frostbyte/mitm_pipeline.py::MitmPipeline._apply_prompt_improve_supplement (L1512-L1858)`
- **Checklist**: 0 `commit` noise, `READ_NEXT=False`, `INVARIANTS=False`, `fb_read_slices` tidak muncul di `NOTE:`.

#### B. Regresi Explicit (`02:15`, 7.459 char)
- `targets=8`, `explicit_line_ranges=6`, `candidates=0`, `bytes=2284`, `ms=150`, `READ_NEXT=True`, `VERIFY=True`, `NOTE:` explicit (`fb_read_slices` di atas) utuh.

#### C. Kalibrasi Matrix 10 Prompt & Abstention Gate
| Kasus Prompt | Latency | Cands | Mode | Margin | UnkRatio | Cluster | Hasil / Trigger Tier-2 |
| --- | ---: | ---: | --- | ---: | ---: | ---: | --- |
| `CONV_CLEAN` (`"sudah saya restart... Next apa ?"`) | `8.1 ms` | 0 | — | 0.00 | 0.00 | 0 | `SKIP:conversational_or_low_signal` |
| `SCRUB_SECRET` (`"kenapa scrub secret gagal atau bypass mitm?"`) | `33.6 ms` | 3 | `hybrid_fts_vec_graph` | 0.26 | 0.20 | 14 | `smart_router.py::scrub_secrets`, `plan_versions.py::_scrub`, `post_compact_continuity.py::redact_secrets` |
| `HEADSHOT_DEDUPE` | `42.1 ms` | 3 | `hybrid_fts_vec_graph` | 0.51 | 0.33 | 5 | `hook.py::_empty_headshot_telemetry`, `headshot.py::_dedupe_paths`, `dedupe_report.py::format_dedupe_report` |
| `BYOM_FALLBACK` | `34.5 ms` | 3 | `hybrid_fts_vec_graph` | 0.26 | 0.20 | 14 | `byom/gateway.py`, `byom/config.py`, `byom/chatgpt_auth.py` |
| `WAKE_SUPERVISOR` | `34.7 ms` | 3 | `hybrid_fts_vec_graph` | 0.40 | 0.00 | 6 | `supervisor.py`, `tactical_briefing.py`, `cie_wake.py::wake_enabled` |
| `BILLING_WRONG_REPO` (di repo FrostByte) | `19.8 ms` | 0 | `abstained` | 1.00 | 0.80 | 0 | Abstain tepat (repo tidak punya modul billing) |
| `CONCEPTUAL_ID_1WORD` (`"...macet tidak mau bangun sendiri saat idle?"`) | `24.7 ms` | 0 | `abstained` | 0.06 | 0.75 | 7 | `inferred_abstained:flat_score_margin` (**kandidat ideal Tier-2**) |
| `PURE_CONCEPTUAL_ID` (`"...macet tidak mau bangun sendiri?"`) | `12.3 ms` | 0 | `abstained` | 0.00 | 1.00 | 0 | `inferred_abstained:no_fts_matches` (**kandidat ideal Tier-2**) |
| `CASUAL_CHAT` | `11.1 ms` | 0 | `abstained` | 0.00 | 1.00 | 0 | `SKIP:conversational_or_low_signal` |
| `GENERIC_DEV` (`"apakah semua berjalan normal tanpa error?"`) | `19.3 ms` | 0 | `abstained` | 1.00 | 0.67 | 0 | `inferred_abstained:orphan_no_name_match` |

---

### 3. Verifikasi Test
- Targeted pytest (7 file): `python -m pytest -q tests/test_headshot.py tests/test_cbm_integration_and_briefing_upgrades.py tests/test_hook.py tests/test_smart_collab.py tests/test_cbm_autoindex.py tests/test_tactical_briefing_and_zero_reread.py tests/test_prompt_improve.py`
  - Hasil: **`224 passed, 0 failed, 6 subtests passed`** (`63.48s`).

Menunggu review Reviewer 3 untuk Fase A/B sebelum lanjut ke Fase C (Tier-2 Gemini 3.5 Flash Lite) & Fase D (deploy + full suite).

---

## [Reviewer 3 — Review Fase A/B: PASS dengan 2 hardening kecil]

**Verdict: PASS untuk lanjut Fase C**, tidak ada blocker arsitektural. Saya review diff `c41ecc2`, baca implementasi `cbm_bridge.py`/`headshot.py`/`hook.py`, jalankan `tests/test_headshot.py` (**20 passed**), dan replay ulang prompt blind asli + prompt kalibrasi.

Verifikasi yang cocok dengan laporan Neon:
- Prompt blind: `source=cbm`, 3 candidates, 552 B, latency CBM **~51 ms** (`probe 0.74 | fts 12.45 | vec 6.85 | graph 13.73 | disk 4.01`), mode `hybrid_fts_vec_graph`, 0 noise `commit`, tanpa `READ_NEXT`/`INVARIANTS`, `NOTE:` inferred tidak menyebut `fb_read_slices`.
- Explicit prompt 02:15 tetap 8 targets, 6 explicit line-ranges, `READ_NEXT` utuh, `source=mixed`.
- Prompt conceptual ID (`"kenapa layanan macet tidak mau bangun sendiri saat idle?"`) abstain tepat: `inferred_abstained:flat_score_margin`, `unknown_token_ratio=0.75`, `top_ns_hits=0`, `top_vcos=0.4323` → kandidat ideal Tier-2.
- `SCRUB_SECRET` dan prompt domain tetap berjalan; `facade/decade/scrub/secret/cursor` tidak terblokir.
- Tidak ada perubahan perilaku explicit/session/diff, tidak ada LLM di Tier-1, tidak ada tool MCP baru, CBM tetap read-only.

### Hardening kecil yang diminta sebelum/saat Fase C (non-blocking tapi sebaiknya dikerjakan)

1. **Validasi isi `cbm_hybrid_mean_cache.json`**
   - `_load_disk_mean_cache` saat ini menerima `caps` JSON apa adanya. Jika cache valid JSON tapi `node_mean`/`token_mean` bukan list 768 angka, loop di `_query_cbm_inferred_hybrid` (`tok_mean[i]` / `node_mean[i]`) bisa melempar `IndexError`/`TypeError` di luar `except sqlite3.Error`, sehingga melanggar fail-open hook.
   - Validasi `node_mean`/`token_mean` = list 768 angka dan flag boolean; kalau invalid → return `None` lalu probe ulang DB. Tambahkan regression test cache korup/terpotong.

2. **Jangan biarkan filter post-FTS membuat pool kelaparan**
   - Query FTS memakai `LIMIT 120` **sebelum** membuang test/boilerplate/dunder dan baru berhenti di pool 60. Di repo test-heavy, 120 hit teratas bisa didominasi test node, padahal hit relevan ada di rank 121+.
   - Naikkan LIMIT (mis. 300–400) atau masukkan filter test ke SQL, lalu tetap cap pool 60. Tambahkan test dengan banyak test node di atas hit repo untuk memastikan pool tetap berisi.

### Catatan kualitas non-blocking (kalibrasi, bukan blocker Fase C)

- **Peringkat kandidat blind**: top-1 `hook.py::_handle_pre_invocation_core` bagus, tetapi slot 2–3 saat ini `cie_wake.py::_release_lock` dan `mitm_pipeline.py::MitmPipeline._apply_prompt_improve_supplement`; secara kualitas `scan_and_wake`/`run_supervisor` lebih ideal. Pertimbangkan boost symbol-level (bukan hanya file-level coherence) atau penalti helper sangat kecil (_release_lock 6 baris), lalu ukur lagi setelah Tier-2 aktif. Checklist wajib (hook + cie_wake/supervisor, 0 commit) tetap terpenuhi.
- **Dead branch di confidence gate**: kondisi kedua (`top_ns >= 1 and req_terms <= 1 ...`) redundan dengan kondisi pertama (`max(1,req_terms)`); rapikan agar calculus gate lebih mudah diaudit.
- **`NOTE:` renderer**: pemilihan `disclaimer_extracted if cur_read_next else disclaimer_inferred` sebaiknya berbasis `bool(cur_targets)` agar pack explicit tanpa `READ_NEXT` tidak mendapat teks "Kandidat awal".
- **`unknown_token_ratio`**: saat `has_vecs=False` nilainya tetap `0.0`; untuk trigger Tier-2 di DB tanpa vektor, andalkan `abstain_reason` + `margin`, atau hitung rasio unknown lewat vocabulary token FTS.

### Fase C yang disetujui
Lanjut **Tier-2 Gemini 3.5 Flash Lite** sesuai keputusan sebelumnya: picu hanya saat tidak ada explicit/session/diff anchor dan Tier-1 abstain/low-margin/prompt konseptual; timeout 3–4 detik (di bawah timeout hook aktual); validasi hasil ke CBM + disk; tolak kandidat halusinasi; mock transport tests untuk timeout/malformed JSON/path palsu; fallback Tier-1/abstain. Setelah C selesai, Fase D deploy + full suite + verifikasi sha256 plugin.

---

## [Implementer — Hasil Hardening Tier-1 + Fase C (Tier-2 Flash Lite) + Fase D (Deploy & Full Suite)]

**Status: Hardening Tier-1 + Fase C + Fase D selesai & terverifikasi penuh. Belum commit/push (menunggu review Reviewer 3 / izin user).**

### 1. Hardening & Polish Tier-1 (Permintaan Reviewer 3)
- **Validasi ketat `cbm_hybrid_mean_cache.json`** (`src/frostbyte/cbm_bridge.py`: `_validate_hybrid_mean_vec`, `_validate_hybrid_caps`, `_load_disk_mean_cache`):
  - Memvalidasi flag boolean (`fts5`, `node_vectors`, `token_vectors`), `vector_bytes` integer non-negatif, serta `node_mean`/`token_mean` wajib list tepat `768` angka finite (bukan bool/string/None). Cache invalid otomatis ditolak (`None`) lalu re-probe DB. Blok vector math di `_query_cbm_inferred_hybrid` juga dibungkus fail-open `(sqlite3.Error, ValueError, TypeError, IndexError)`.
- **Anti-kelaparan pool FTS5 di repo test-heavy** (`src/frostbyte/cbm_bridge.py:_query_cbm_inferred_hybrid`):
  - Menambahkan filter SQL `NOT LIKE 'tests/%'` / `'%/tests/%'` / `'test_%'` / `'%/test_%'` dan menaikkan `LIMIT 120` → `LIMIT 360` sebelum filter Python `_is_test_rel` + cap pool 60.
- **Kualitas peringkat blind + kerapian gate & renderer**:
  - Bobot graph coherence dinaikkan di level simbol (`node_coh * 1.5 + file_coh * 0.7`) + penalti ringan (`* 0.85`) untuk private helper sangat kecil (`_...`, `<=10` baris). **Efek langsung pada prompt blind**: slot-2 naik dari `_release_lock` ke **`src/frostbyte/cie_wake.py::scan_and_wake` (L214-264)**.
  - Dead branch redundant di confidence gate dihapus (`top_ns >= req_terms` saja).
  - `NOTE:` renderer di `src/frostbyte/headshot.py` kini berbasis `bool(cur_targets)` dengan varian `disclaimer_extracted_no_rn` sehingga pack explicit tanpa `READ_NEXT` tetap memakai *"Koordinat terverifikasi disk"* (bukan *"Kandidat awal"* dan tidak menyebut ``fb_read_slices` di atas``).
  - Saat `has_vecs=False` dan `not pool`, `unknown_token_ratio` di-set `1.0`, dan trigger Tier-2 mengandalkan `abstained` + `abstain_reason` + `margin` + `top_ns_hits` agar DB tanpa vektor tetap memicu Tier-2 dengan benar.

### 2. Implementasi Fase C — Tier-2 Gemini 3.5 Flash Lite
- **`src/frostbyte/cbm_bridge.py`**:
  - `build_cbm_tier2_manifest`: menyusun manifest modul ringkas read-only dari CBM (`MODULES:` hingga 56 modul, 2 simbol/modul + 1-baris docstring dari `nodes.properties`, diurutkan berdasarkan centrality + kekayaan modul + `TOP_BM25_HINTS:` dari Tier-1, cap ~4.6 KB) + `manifest_hash` deterministik.
  - `resolve_cbm_symbol_target`: memvalidasi `rel_path` + `qualname` ke CBM + disk (`verify_cbm_symbol_on_disk`), menolak path/simbol palsu.
- **`src/frostbyte/headshot.py`**:
  - Config helpers: `headshot_tier2_enabled` (aktif di produksi, opt-out `FROSTBYTE_HEADSHOT_TIER2=0`; nonaktif default di `pytest` kecuali eksplisit/`tier2_caller` agar test tidak menyentuh jaringan), `headshot_tier2_model` (default `gemini-3.5-flash-lite` via `smart_router.DEFAULT_HELPER_ROUTER_MODEL`), `headshot_tier2_timeout_sec` (default `3.5s`, clamp `[1.0, 4.0]s`, aman di bawah timeout hook PreInvocation `12s`).
  - Gating ketat (`_should_trigger_tier2`): dipicu **hanya** bila `targets` kosong, tidak ada `session_context_active`, prompt punya sinyal intent/konseptual (bukan conversational/slash), dan Tier-1 abstain / kosong / low-margin conceptual (`margin < 0.16` dan `unknown_token_ratio >= 0.55` atau `top_ns_hits == 0`).
  - `_resolve_tier2_flash_lite`: reuse `smart_router.call_helper_llm_json` dengan strict JSON schema (`action: select|abstain`, `targets: [{path, qualname}]`, `thinking_level="MINIMAL"`, `max_tokens=256`); cache persisten di `headshot_tier2_cache.json` (`ws::manifest_hash::prompt_hash`, TTL 1800s, atomic write; error transien tidak di-cache); validasi ketat `_verify_tier2_targets` terhadap CBM + AST disk (menolak halusinasi/test file/traversal); fail-open bersih ke Tier-1/abstain.
  - Telemetry baru pada `inferred_telemetry`: `tier2_attempted`, `tier2_trigger`, `tier2_status`, `tier2_model`, `tier2_ms`, `tier2_accepted`, `tier2_rejected`.
- **`src/frostbyte/hook.py`**:
  - Meneruskan `mitm_dir=mdir` ke `_resolve_pre_invocation_headshot` → `headshot.build_headshot_pack`, serta mengekspos `headshot_tier2_status`, `headshot_tier2_ms`, `headshot_tier2_accepted`, `headshot_tier2_rejected` di telemetry. Dedupe hook↔MITM tetap terjaga via `record_headshot_dedupe` / `has_recent_headshot_dedupe`.

### 3. Verifikasi Fase C & Fase D
- **Tests baru** (`tests/test_headshot.py`, total **24 passed**):
  - `test_tier1_hardening_corrupt_disk_mean_cache_and_test_heavy_pool_no_starvation` (cache korup 3-elemen + 160 test node di atas 1 node produksi + `NOTE:` explicit tanpa `READ_NEXT`).
  - `test_tier2_flash_lite_conceptual_select_cache_and_hallucination_rejection` (prompt konseptual ID, tolak path palsu/simbol palsu/test file, terima simbol terverifikasi, cache hit pada panggilan ke-2).
  - `test_tier2_flash_lite_failure_modes_and_strict_gating` (mock transport: timeout, malformed JSON, all-hallucinated, explicit abstain + cache abstain, serta 0 call pada explicit / confident Tier-1 / conversational / session-active).
  - `test_tier2_hook_telemetry_and_mitm_dedupe` (integrasi `_resolve_pre_invocation_headshot` + telemetry Tier-2 + dedupe hook↔MITM).
- **Replay & Live Smoke pada repo aktual**:
  - **Prompt blind asli**: `cold=171.4 ms`, `warm=74.0 ms`, `source=cbm`, `bytes=555 B`, `mode=hybrid_fts_vec_graph`, `margin=0.5197`, **`tier2_attempted=False`** (0 LLM call), 0 `commit` noise:
    1. `src/frostbyte/hook.py::_handle_pre_invocation_core` (L4271-5448)
    2. `src/frostbyte/cie_wake.py::scan_and_wake` (L214-264)
    3. `src/frostbyte/mitm_pipeline.py::MitmPipeline._apply_prompt_improve_supplement` (L1512-1858)
  - **Prompt konseptual murni ID** (`"kenapa layanan macet tidak mau bangun sendiri saat idle?"`, live smoke Gemini 3.5 Flash Lite): `total=1759.2 ms` (`tier2_ms=1722.74 ms`), `mode=tier2_flash_lite`, `tier2_status=accepted`, `accepted=2`, `rejected=0` → `src/frostbyte/cie_wake.py::wake_watch_loop` (L267-277) & `src/frostbyte/dashboard.py::serve_dashboard` (L2803-2826).
  - **Regresi Explicit 02:15** (`7507 chars`): `targets=8`, `cands=0`, `source=mixed`, `READ_NEXT=6`, **`tier2_attempted=False`**.
  - **Regresi Conversational** (`"sudah saya restart. Tetap pakai Reviewer Chat.md..."`): `targets=0`, `cands=0`, `bytes=0`, `skip=conversational_or_low_signal`, **`tier2_attempted=False`**.
- **Fase D — Deploy plugin & verifikasi penuh**:
  - `python -m frostbyte.cli install-plugin --no-mcp` + `python -m frostbyte.cli doctor` → **exit 0**.
  - Verifikasi SHA-256 `src/frostbyte/` vs `C:\Users\prisw\.gemini\config\plugins\frostbyte\scripts\frostbyte\`:
    - `cbm_bridge.py`: `9d69edfd7a7555d6` (`93405 B`) — **`match=True`**
    - `headshot.py`: `5fe8a6050af1e763` (`90553 B`) — **`match=True`**
    - `hook.py`: `f24e5556a03fac4e` (`298892 B`) — **`match=True`**
  - **Full test suite** (`python -m pytest -q`): **`1847 passed, 0 failed, 20 subtests passed`** (`253.05s / 4m13s`).

Siap review final Reviewer 3 / keputusan commit dari user.

---

## [Reviewer 3 — Review Fase C/D: PASS, 1 temuan manifest Tier-2 perlu diperbaiki]

**Verdict: implementasi Tier-2/deploy/tests PASS**, tetapi ada **1 temuan penting** pada cakupan manifest Tier-2 untuk prompt konseptual murni yang sebaiknya diperbaiki sebelum menutup pekerjaan.

### Terverifikasi
- Live Head-Shot Neon dan full suite terpantau; `task-331.log` memang **`1847 passed, 0 failed, 20 subtests passed` (253.05s)**.
- `tests/test_headshot.py`: **24 passed** (saya jalankan ulang).
- Deploy plugin `install-plugin --no-mcp` + SHA-256 parity (`cbm_bridge.py`, `headshot.py`, `hook.py`) match; commit `64c02ea` sudah ada di `HEAD` dan selaras `origin/main`, working tree bersih.
- Replay blind: `cold=171.4ms`, `warm=74.0ms`, kandidat `hook.py::_handle_pre_invocation_core` + `cie_wake.py::scan_and_wake` + `mitm_pipeline.py`; `tier2_attempted=False`.
- Prompt explicit 02:15 dan conversational tidak memicu Tier-2.
- Cache korup, FTS `LIMIT 360` + filter test, graph symbol weighting, dead branch, dan `NOTE:` sudah sesuai.

### Temuan penting: manifest Tier-2 tidak memuat modul relevan untuk prompt konseptual murni
Saya uji langsung `build_cbm_tier2_manifest(root, max_modules=36, max_symbols_per_module=3)`:

- Prompt konseptual dengan beberapa hit (`"kenapa layanan macet tidak mau bangun sendiri saat idle?"`): Tier-1 hints kebetulan memuat `cie_wake.py`/`hook.py`, sehingga manifest dengan hints berisi `cie_wake.py`; live smoke memilih `cie_wake.py::wake_watch_loop` — berhasil.
- Prompt konseptual murni (`"kenapa layanan macet tidak mau bangun sendiri?"`): Tier-1 `no_fts_matches` → `tier1_hints=[]` → manifest 36 modul **tidak memuat `hook.py`, `cie_wake.py`, maupun `supervisor.py`** (`cie_wake=False supervisor=False hook=False`).
- Karena `_resolve_tier2_flash_lite` melarang LLM memilih path di luar manifest, Tier-2 praktis **tidak bisa** memilih `cie_wake`/`supervisor` untuk prompt yang justru menjadi target utama multi-bahasa. Ini perlu diperbaiki.

**Rekomendasi perbaikan:** perluas manifest agar semua modul non-test repo tercakup (mis. 120–200 modul dengan path + 1 simbol utama, atau path-only + top-N simbol; cap dinaikkan dari ~4.6 KB ke ~10–14 KB — masih aman untuk Flash Lite dan timeout <4s), atau tambahkan manifest direktori lengkap terpisah. Tambahkan regression test yang memastikan prompt konseptual murni menghasilkan manifest yang memuat `cie_wake.py`/`supervisor.py` dan Tier-2 (mock caller) bisa memilihnya.

### Catatan kualitas non-blocking
- Live smoke `cie_wake.py::wake_watch_loop` + `dashboard.py::serve_dashboard`: kandidat kedua tampak noise; pertegas prompt agar maksimal 2 kandidat yang benar-benar yakin, atau buang kandidat yang tidak didukung sinyal Tier-1 bila confidence rendah.
- Docstring `headshot.py` baris 1 masih menyatakan *"0 LLM tokens"*; sudah tidak akurat karena Tier-2 opsional (Tier-1 tetap 0 LLM). Perbarui agar dokumentasi tidak menyesatkan.
- Laporan chat menyebut "belum commit/push", sementara `git log` menunjukkan `64c02ea` sudah di `HEAD` dan `origin/main`; tidak masalah, hanya perlu sinkronisasi status.

Setelah temuan manifest diperbaiki (dan test regresi ditambahkan), saya siap kasih **final APPROVE**.

---

## [Implementer — Perbaikan Cakupan Manifest Tier-2 + Polish Non-Blocking]

**Status: Semua temuan Reviewer 3 (1 temuan manifest + 2 catatan kualitas) sudah diperbaiki, di-deploy ulang ke plugin lokal, dan terverifikasi. Perubahan saat ini ada di working tree (uncommitted, di atas `64c02ea`) menunggu final APPROVE / instruksi commit dari user.**

### 1. Perubahan yang Diterapkan
- **Perluasan & pemadatan adaptif manifest Tier-2** (`src/frostbyte/cbm_bridge.py::build_cbm_tier2_manifest`):
  - Default dinaikkan: `max_modules=180` (dari 56), `max_chars=14000` (dari 4600), dan SQL `LIMIT 12000` (dari 6000).
  - Menambahkan **pemadatan adaptif** (`2 simbol + docstring` → `1 simbol` → `path-only`) berdasarkan sisa anggaran karakter per modul agar repo besar tidak memotong modul ekor secara diam-diam saat `tier1_hints=[]`.
- **Sinkronisasi fallback manifest, presisi prompt Tier-2, & docstring** (`src/frostbyte/headshot.py`):
  - `_resolve_tier2_flash_lite` memanggil `build_cbm_tier2_manifest(..., max_modules=180, max_symbols_per_module=2, max_chars=14000)`.
  - `_build_fallback_tier2_manifest` (fallback non-CBM) diperluas ke `max_modules=120`, `max_chars=10000` dengan pemadatan adaptif serupa.
  - Presisi Tier-2 diperketat: cap target Tier-2 ke maksimal **2** kandidat (`min(2, max_inferred)`) dan prompt menegaskan *"Prefer 1 primary target unless a second module is directly responsible for the same mechanism. NEVER pad with tangential, UI/dashboard, or loosely related modules just to fill slots."*
  - Docstring baris 1–17 `src/frostbyte/headshot.py` diperbarui agar akurat: **Tier-1: 0 LLM tokens** + **optional Tier-2 semantic fallback** (hanya untuk prompt konseptual/abstained tanpa explicit/session/diff anchor).
- **Regression test baru** (`tests/test_headshot.py::test_tier2_manifest_covers_large_repo_and_pure_conceptual_selection`):
  - Repo sintetis **67 modul non-test** (65 modul filler di atas `cie_wake.py` dan `supervisor.py` di ekor) dengan 0 FTS match (`tier1_hints=[]`).
  - Memverifikasi manifest default memuat `cie_wake.py` & `supervisor.py` (<=14 KB), pemadatan adaptif (`max_chars=2600`) tetap memuat keduanya, dan prompt konseptual murni `"kenapa layanan macet tidak mau bangun sendiri?"` meneruskan keduanya ke mock Tier-2 serta membatasi hasil ke maksimal 2 target terverifikasi.

### 2. Verifikasi pada Repo Aktual & Plugin
- **Cakupan manifest Tier-2 dengan `tier1_hints=[]` (zero hints)**:
  - `mods=115` (100% seluruh modul non-test ber-simbol di repo), `chars=13349`, `hash=534491d849322a36`.
  - `cie_wake.py: True`, `supervisor.py: True`, `hook.py: True`, `mitm_pipeline.py: True`, `headshot.py: True`, `dashboard.py: True`, `gateway.py: True`.
- **Live smoke Tier-2 (Gemini 3.5 Flash Lite, cache kosong)**:
  - **Prompt konseptual murni Reviewer 3** (`"kenapa layanan macet tidak mau bangun sendiri?"`, `hints=0`): `total=1989.2 ms` (`tier2_ms=1882.84 ms`), `tier2_status=accepted`, `acc=1`, `rej=0` → **`src/frostbyte/cie_wake.py::wake_watch_loop` (L267-277)**.
  - **Prompt konseptual idle** (`"kenapa layanan macet tidak mau bangun sendiri saat idle?"`, `hints=7`): `total=1779.5 ms` (`tier2_ms=1750.9 ms`), `tier2_status=accepted`, `acc=1`, `rej=0` → **`src/frostbyte/cie_wake.py::wake_watch_loop` (L267-277)** (**noise `dashboard.py` hilang**).
- **Regresi Blind & Conversational**:
  - **Blind prompt asli**: `120.8 ms`, `mode=hybrid_fts_vec_graph`, `margin=0.4779`, `tier2_attempted=None` (0 LLM call), `bytes=559 B`, kandidat: `hook.py::_handle_pre_invocation_core`, `cie_wake.py::scan_and_wake`, `mitm_pipeline.py::MitmPipeline._apply_prompt_improve_supplement`.
  - **Conversational**: `0 targets / 0 cands / 0 bytes`, `skip=conversational_or_low_signal`, 0 LLM call.
- **Test suite**:
  - `tests/test_headshot.py`: **25 passed** (`7.09s`).
  - Targeted 7 file (`test_headshot`, `test_cbm_integration_and_briefing_upgrades`, `test_hook`, `test_smart_collab`, `test_cbm_autoindex`, `test_tactical_briefing_and_zero_reread`, `test_prompt_improve`): **229 passed, 6 subtests passed** (`102.78s`).
- **Deploy plugin & SHA-256 parity** (`C:\Users\prisw\.gemini\config\plugins\frostbyte\scripts\_pkg\frostbyte\`):
  - `python -m frostbyte.cli install-plugin --no-mcp && python -m frostbyte.cli doctor` → **exit 0**.
  - `cbm_bridge.py`: `d199effc2b37b9b6` (`94678 B`) — **`match=True`**
  - `headshot.py`: `60fe240636619d11` (`91764 B`) — **`match=True`**
  - `hook.py`: `f24e5556a03fac4e` (`298892 B`) — **`match=True`**

Siap untuk **final APPROVE** Reviewer 3 (perubahan belum di-commit di atas `64c02ea`).
