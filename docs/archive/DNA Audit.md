# Verdict: **STOP — PERBAIKI FONDASI DULU**

FrostByte di HEAD `ab879e0` **terbukti hemat pada turn rutin**. Median uncached Gemini **2.871 token**, BYOM GPT **809 token**; **97,8%** turn rutin Gemini dan **100%** turn rutin BYOM GPT berada di bawah batas kompromi 8k. Kedua provider juga kembali memakai cache pada turn kedua setelah `/compact`.

Namun, penghematan itu belum memenuhi tiga pilar sekaligus. Di sandbox, saya mereproduksi **pin konteks lintas tab**, **pin hilang saat dua penulis bertabrakan**, dan **fakta penting terbuang dari output tool tanpa referensi pemulihan**. Ini alasan menghentikan **adopsi DNA baru**, bukan rekomendasi mematikan FrostByte atau membuang optimasi yang sudah terbukti berguna.

**Verifikasi:** suite 10 modul yang diminta menghasilkan **146 passed, 0 failed, 0 skipped** dalam **13,40 detik** pytest di salinan sementara dari `git archive ab879e0`. HEAD dan worktree tetap sama dan bersih pada pemeriksaan akhir. Saya tidak mengedit repo, commit/push, menulis ke direktori live MITM, atau me-restart proses. [Log suite](file:///C:/Users/prisw/.gemini/antigravity/brain/d4cda435-a109-4f61-9902-ee2c2a4cd97d/.system_generated/tasks/task-234.log)

## 1. Matriks DNA vs tiga pilar

| DNA / subsistem | Pilar 1 — Hemat & cache | Pilar 2 — Efektif & minim turn | Pilar 3 — Kualitas & anti-halu | Bukti empiris | Rekomendasi |
|---|---|---|---|---|---|
| **`agy-byom` + BYOM optimizer** | Cache rutin kuat; adaptive thinking **default off**, tetapi masih bisa diaktifkan lewat konfigurasi BYOM. Gemini mematikannya eksplisit. | Prompt stripping aktif. Batas output Codex ditandai tidak didukung; jangan menyamakan nilai cap lokal dengan enforcement upstream. | Tidak ada bukti wire bahwa `reasoning.effort` dan seluruh prefix identik antarturn. | 111 turn rutin: p90 **4.157** uncached; 17/17 baris ledger BYOM sampel mencatat stripping, total **842.571 karakter**. [BYOM shaping](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/optimizer.py#L421-L446) · [Gemini shaping](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L2967-L2972) | **KEEP / TUNE** |
| **BYOM ChatGPT ↔ Codex quota** | Bukan penghemat token langsung. | State dan histori quota terisi; berguna untuk melihat burn. | Ada dua salinan yang bisa mundur atau berbeda saat update tak berurutan. | State live dan histori bergerak dari **80% → 79% → 78%** sisa 5 jam; probe terpisah membuktikan update lama dapat menimpa yang baru. [Wiring quota](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L869-L888) | **FIX** |
| **`context-mode` + `sqz` + `ponytail`** | Tail rewrite aktif; BM25 terhubung ke pre-send dan hook. Jumlah karakter bukan penghematan token kausal per DNA. | Indeks dan jurnal tersedia untuk pemulihan serta resume. Belum terukur apakah jumlah turn atau reread turun. | Jalur arsip BM25 berbeda dari elider SQZ yang bisa menghilangkan fakta tanpa pointer; keduanya tidak boleh dilabeli sama-sama lossless. | DB bersama: **2.992 sources, 12.392 chunks, 122 event**. Ledger mencatat tail rewrite pada **17/116 Gemini** dan **6/17 BYOM**. [Pre-send BM25](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L1339-L1351) · [Resume journal](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/hook.py#L3339-L3347) | **KEEP / TUNE** |
| **Headroom 6-DNA** | JSON/CSV, folding, dan elision punya call site aktif. Cold recompact punya syarat eligibility; **0** event `COLD-PREFIX-RECOMPACT` di `debug.jsonl` yang tersedia. | CSV padat bisa membantu; elision tanpa pointer bisa memaksa baca ulang atau, lebih buruk, membuat AI tidak tahu apa yang hilang. | CSV lossless lolos probe tipe/null/key absen/nested/newline. Dense elision **gagal** menjaga fakta. | CSV **13.995 → 7.634 karakter**, data hasil ekspansi identik. Fixture SQZ **1.923 → 100 karakter**, fakta di akhir hilang. [Tail compactor](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L140-L188) · [Cold eligibility](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L3037-L3049) | **KEEP lossless / FIX elider** |
| **Serena: symbol/bundle/outline/impact + edit gates** | Skeleton dan outline memang tersedia sebagai jalur baca yang lebih kecil; kontribusi live per fitur belum terukur. | Navigasi membantu menemukan target. Raw read tambahan sebelum edit adalah biaya yang disengaja, bukan pemborosan yang boleh dihilangkan. | Dua jalur edit MCP yang diperiksa memaksa raw read dan syntax; import/member guards aktif. Snap dan banner navigasi terpasang. Breaking-signature menghasilkan **peringatan**, bukan hard gate. | Suite edit guards dan Serena lulus. Belum ada angka live false-positive, false-negative, atau reread akibat gate. [Jalur edit MCP](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mcp_server.py#L981-L1029) · [Gate AST](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L1192-L1239) · [Peringatan signature](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/composite_tools.py#L1368-L1380) | **KEEP** |
| **Post-Compact + Epoch Memory + Live Git** | Cache kembali pada turn kedua. Itu bukan bukti seluruh prefix identik byte demi byte. | Kedua blok terlihat pada pin Gemini dan BYOM. Turn pertama BYOM terbaru **19.664 token**, Gemini **25.535–28.784**. Belum ada pengukuran akurasi kerja turn pertama. | Isolasi pin dan update bersamaan gagal di probe; staged diff tidak ikut tertangkap. | **5 pin, 4 entri snapshot, 30 epoch record**. Header Git live baru tidak ditemukan pada pin tersimpan yang diperiksa; sampel ini tidak membuktikan jalur Git pada `ab879e0` sudah berjalan live. [Injeksi BYOM](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/optimizer.py#L540-L558) · [Capture working set](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/post_compact_continuity.py#L670-L698) | **FIX** |

**Kesimpulan soal dead code:** ada bukti panggilan dan aktivitas untuk stripping, tail rewrite, indexing/journal, dan post-compact. **Nol event cold recompact bukan bukti dead code**: kondisi pemicunya sempit, dan counter per fitur belum cukup untuk membedakan “tidak memenuhi syarat”, “jalan tetapi tidak hemat”, dan “tidak dijalankan”. Tidak ada dasar untuk `DROP` satu subsistem penuh.

## 2. Telemetri live

### Uncached token per request

Dari [usage.jsonl](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/usage.jsonl): **180 Gemini** dan **141 BYOM GPT** HTTP `200` dengan prompt dan cache numerik valid. Cutoff `2026-12-28 18:12:02 UTC`; sampel Gemini dimulai `28 Des 17:06:46 UTC`, BYOM `25 Des 07:30:41 UTC`. Semua baris BYOM berlabel `provider_reported`; baris Gemini tidak mengisi `usage_source`. Persentil memakai *nearest rank*. Ini statistik per request, bukan delta terhadap request sebelumnya.

| Provider / kategori | n | Median | p75 | p90 | Maks | ≤4k | ≤8k | >8k |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Gemini — rutin hangat | 135 | 2.871 | 3.772 | 5.272 | 16.421 | 79,3% | 97,8% | 2,2% |
| Gemini — reasoning lain | 18 | 2.512 | 2.781 | 3.784 | 15.230 | 94,4% | 94,4% | 5,6% |
| Gemini — tool error | 23 | 3.032 | 3.918 | 10.284 | 18.262 | 78,3% | 82,6% | 17,4% |
| Gemini — checkpoint | 2 | 45.530 | 52.465 | 52.465 | 52.465 | 0% | 0% | 100% |
| Gemini — turn pertama pasca-compact | 2 | 27.159,5 | 28.784 | 28.784 | 28.784 | 0% | 0% | 100% |
| BYOM GPT — rutin hangat | 111 | 809 | 2.410 | 4.157 | 7.489 | 87,4% | 100% | 0% |
| BYOM GPT — reasoning lain | 11 | 5.302 | 8.501 | 10.369 | 17.206 | 45,5% | 72,7% | 27,3% |
| BYOM GPT — tool error | 15 | 1.593 | 1.980 | 3.915 | 4.256 | 93,3% | 100% | 0% |
| BYOM GPT — checkpoint | 2 | 28.070,5 | 40.971 | 40.971 | 40.971 | 0% | 0% | 100% |
| BYOM GPT — turn pertama pasca-compact | 2 | 11.106,5 | 13.264 | 13.264 | 13.264 | 0% | 0% | 100% |
| Helper / prompt improve — jendela Gemini hingga cutoff | 10 | — | — | — | — | — | — | — |

Kesepuluh helper memakai **1.035–1.663 token prompt**, tetapi `cached_tokens` kosong. Saya tidak mengubah nilai kosong menjadi nol. Turn pertama pasca-compact tidak dinilai sebagai turn rutin; menaikkan ambang rutin untuk menutupi biaya checkpoint akan menyamarkan biaya sebenarnya.

### Stabilitas cache dan spike >8k

| Provider | Rata-rata rasio per request | Rasio tertimbang token | Spike >8k | Drop kandidat yang tidak terkait checkpoint |
|---|---:|---:|---:|---:|
| Gemini | 94,2% | 96,6% | 12/180 | 0 menurut detektor sampel |
| BYOM GPT | 90,1% | 95,0% | 7/141 | 0 menurut detektor sampel |

Detektor membandingkan request sukses berurutan dengan model dan sesi sama saat cached tokens turun **lebih dari 20%** dari nilai sebelumnya. Dua kandidat Gemini jatuh dari **246.851 → 0** dan **178.156 → 0**, dengan gap **101** dan **166 detik**. Keduanya bertepatan dengan checkpoint Flash Lite lalu resume Neon. Baris checkpoint Gemini tidak memiliki session ID, jadi atribusinya berdasarkan urutan waktu, pola reset/reuse, dan log injeksi—bukan join ID langsung. Tidak ada `cache_drop_reason` pada baris sampel yang bisa membuktikan akar penyebab spike lain. **Nol kandidat di luar checkpoint bukan jaminan nol mutasi prefix, nol drop kecil, atau nol kegagalan pada request non-200.**

Lima spike terbesar semuanya terkait checkpoint atau cold resume; data tidak mendukung lima akar masalah yang berbeda:

| Spike | Uncached | Atribusi yang didukung |
|---|---:|---|
| [Gemini `17:33:49 UTC`](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/usage.jsonl#L26923) | 52.465 | Checkpoint; cache 0 |
| [BYOM `17:16:08 UTC`](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/usage.jsonl#L26873) | 40.971 | Checkpoint; cache 0 |
| [Gemini `17:51:34 UTC`](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/usage.jsonl#L26974) | 38.595 | Checkpoint; cache 0 |
| [Gemini `17:34:44 UTC`](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/usage.jsonl#L26925) | 28.784 | Turn pertama pasca-compact; cache 0 |
| [Gemini `17:51:49 UTC`](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/usage.jsonl#L26975) | 25.535 | Turn pertama pasca-compact; cache 0 |

**Yang perlu dituning di luar checkpoint:** satu [Gemini `tool_error`](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/usage.jsonl#L26949) memakai **18.262 uncached** meski masih mendapat **82.257** cached; satu [BYOM reasoning](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/usage.jsonl#L26924) memakai **17.206 uncached** dengan **12.800** cached. Keduanya spike nyata, tetapi log belum membuktikan apakah tambahan berasal dari output tool, perubahan prefix, atau penyebab lain. Label shaping `maxOutputTokens` bukan bukti penyebab spike **input**.

### Sebelum dan sesudah `/compact`

Notasi pada turn 2–6: **cached / prompt**. Dua pin yang ditampilkan cocok dengan ukuran bundle snapshot masing-masing; ini bukan verifikasi bahwa setiap pin historis memiliki dua blok.

| Siklus | Prompt sebelum | Pin: Epoch + Bundle | Turn 1: prompt / cache | Turn 2–6: cached / prompt |
|---|---:|---:|---:|---|
| [Gemini `17:51 UTC`](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/usage.jsonl#L26967-L26981) | 181.928 | 7.201 + 28.042 karakter | 25.535 / 0 | 25.536/28.888 · 26.839/30.176 · 28.127/30.461 · 28.412/30.723 · 30.625/32.920 |
| [BYOM GPT `17:48 UTC`](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/usage.jsonl#L26964-L26973) | 31.896 | 3.871 + 17.481 karakter | 19.664 / 6.400 | 19.650/19.877 · 19.863/21.887 · 21.873/22.641 · 22.627/24.404 · 24.390/25.584 |

Siklus sebelumnya juga menunjukkan variasi: Gemini **249.370 → 28.784 token** pada turn pertama, BYOM **134.981 → 15.349 token**. Jadi target 20–25k bukan hasil konsisten, dan **jumlah token saja tidak mengukur apakah AI bisa melanjutkan akurat**. Ada satu pin tersimpan berisi bundle tanpa Epoch Memory. Semua pin yang diperiksa tidak memuat header `GIT HEAD (LIVE AT COMPACT)`; snapshot BYOM terbaru yang cocok dengan siklus di tabel juga mencatat `working_set_chars=0`. Saya tidak menyimpulkan fitur Git mati: probe lokal pada HEAD membuktikan header muncul, tetapi **telemetri tidak membuktikan capture Git live pada revisi yang sedang berjalan**.

### DNA yang terlihat bekerja di lapangan

- **Terlihat aktif:** [ledger](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/ledger.jsonl) menunjukkan stripping pada **17/17** request BYOM di sampel, post-compact tercatat pada **17/17**, dan pemangkasan thought tercatat sebesar **22.638 karakter** pada **11/116** request Gemini. Jumlah `post_compact_chars` antarturn adalah konteks yang dikirim ulang, bukan manfaat baru atau token yang dihemat.
- **Terlihat dipakai, manfaat belum terisolasi:** [ContextStore bersama](file:///C:/Users/prisw/AppData/Local/frostbyte/context.db) berisi **2.992 sources, 12.392 chunks, 122 event, 30 epoch**. Jalur Gemini dan BYOM menunjuk ke DB **induk** direktori MITM, bukan [DB di dalam direktori MITM](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/context.db) yang kosong pada tabel yang diperiksa. [Wiring BYOM](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/optimizer.py#L225-L233) · [Wiring Gemini](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L2062-L2068)
- **Belum bisa diatribusikan:** tidak ada hit cold recompact pada [debug log](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/debug.jsonl) yang tersedia. Tidak ada angka per fitur yang cukup untuk merangking manfaat praktis CSV, folding, skeleton, bundle read, atau edit guards, maupun membuktikan AI butuh lebih sedikit turn.
- **Quota benar-benar tercermin di state dan seri histori:** [cache BYOM](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/byom_chatgpt_quota.json), [state Codex](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/codex_quota_state.json), dan [histori Codex](file:///C:/Users/prisw/AppData/Local/frostbyte/mitm/codex_quota_history.jsonl#L816-L818) menunjukkan sumber dan reset window yang konsisten pada pembacaan yang diperiksa. Tampilan chart di browser tidak diuji.

## 3. Temuan P0 / P1 / P2

**P0 — Tidak ada insiden P0 live yang terverifikasi.** Temuan di bawah direproduksi di sandbox; keberadaan lima pin saat audit tidak membuktikan tidak pernah ada kebocoran atau clobber di masa lalu.

| ID | Lokasi dan reproduksi | Dampak |
|---|---|---|
| **P1-01 — Pin bisa bocor lintas tab di repo yang sama** | [Post-compact `1014–1038`](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/post_compact_continuity.py#L1014-L1038). Kunci pin memakai `cwd` dan teks ringkasan, lalu fast path mengembalikan pin **sebelum** pemeriksaan session. Probe tanpa mock parser: tab B dengan ID berbeda, cwd dan ringkasan identik menerima payload sintetis tab A. | Fakta, keputusan, atau instruksi tab A bisa masuk ke tab B. Ini bukan benturan hash; input kuncinya memang sama. |
| **P1-02 — Atomic replace tidak mencegah lost update** | [Pin `775–800`](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/post_compact_continuity.py#L775-L800) · [Snapshot `823–848`](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/post_compact_continuity.py#L823-L848). Dua instance store dipaksa sama-sama selesai membaca state lama sebelum menulis. **Ekspektasi 2 pin; aktual 1**. Snapshot memakai pola read–merge–replace yang sama; probe deterministik dilakukan untuk pin. [Log probe](file:///C:/Users/prisw/.gemini/antigravity/brain/d4cda435-a109-4f61-9902-ee2c2a4cd97d/.system_generated/tasks/task-253.log) | Penulis terakhir dapat menghapus update penulis lain walaupun JSON tetap valid. Sesi terdampak dapat kehilangan konteks atau gagal memakai ulang pin. |
| **P1-03 — Jalur yang disebut lossless membuang fakta tanpa sumber pemulihan** | [SQZ `112–117`, `155–188`](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_summarizer.py#L112-L188) · [Elider `741–755`](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/headroom_transforms.py#L741-L755). Satu baris JS pada `functionResponse` dipangkas **1.923 → 100 karakter**; `DENY_SYNTHETIC` hilang dan respons pengganti tidak punya `source_id`. | AI melihat bahwa ada elision, tetapi tidak tahu bahwa keputusan penting ada di bagian yang hilang dan tidak mendapat pointer untuk mengambilnya kembali. |
| **P2-01 — Git status menangkap staged file, working diff tidak** | [Status dan daftar file `490–519`](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/post_compact_continuity.py#L490-L519) · [Pengambilan hunk `534–555`](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/post_compact_continuity.py#L534-L555). Repo temporer dengan satu perubahan staged-only: `staged_status=True`, `live_head=True`, `staged_hunk=False`. | AI tahu ada file staged namun tidak melihat perubahan yang sedang disiapkan jika ia mengandalkan bundle. Ini tidak membatalkan perbaikan branch/HEAD di `109a09b`. |
| **P2-02 — Quota lama dapat menimpa quota lebih baru** | [Auth `883–888`](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L883-L888) memanggil sync dengan `force_overwrite=True`, yang melewati [freshness guard `1423–1438`](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1423-L1438). Probe: setelah `30% used` pada `14:13:30 UTC`, input lama `10%` pada `14:13:20 UTC` membuat state mundur ke waktu dan nilai lama. | Respons selesai tak berurutan bisa membuat dashboard menampilkan sisa quota terlalu optimistis. Regresi ini belum teramati pada histori live yang diperiksa. |

## 4. Prioritas sebelum adopsi DNA berikutnya

1. **Buat pin versioned yang terikat sesi dan workspace, lalu serialisasi update state.** Validasi identitas sebelum fast path; jangan menggunakan pin lama tanpa identitas sebagai fallback lintas tab. Pakai transaksi atau lock lintas proses untuk seluruh read–merge–write. Jadikan probe ringkasan identik dan dua penulis bersamaan tes regresi.
2. **Jangan buang fakta tanpa jalur pemulihan.** Pertahankan CSV dan folding yang lulus round-trip. Untuk dense elision, simpan raw yang bisa diambil lewat `source_id`; jika penyimpanan gagal atau tipe output tidak aman untuk dielide, teruskan output asli.
3. **Lengkapi bukti post-compact, bukan sekadar mengejar 25k.** Tangkap staged dan unstaged diff secara terpisah. Pada evaluasi berikutnya, ukur kemampuan turn pertama menyebut branch, HEAD, perubahan staged, dan keputusan terakhir secara akurat. Rekam hash prefix wire dan `reasoning.effort` efektif secara terpisah dari `context_config_hash`, tanpa menyimpan isi prompt.
4. **Terapkan freshness quota yang monoton pada semua penulis.** Jangan biarkan `force_overwrite` menerima observasi lebih tua untuk akun/window yang sama. Tambahkan regresi out-of-order dan cek state/histori, bukan hanya file cache BYOM.
5. **Tambahkan counter per DNA sebelum tuning atau drop.** Untuk tiap transform, ukur eligible/applied/skipped, karakter yang dihemat, ada/tidaknya pointer pemulihan, dan reread berikutnya. Prioritaskan spike Gemini `tool_error` dan BYOM reasoning; jangan mengorbankan gate raw-read karena ingin memperbaiki rata-rata turn.

Yang sudah layak dipertahankan: **cache rutin, BYOM stripping, transform lossless yang teruji, dan edit gates**. Syarat membuka adopsi berikutnya: **tutup P1-01–P1-03 terlebih dahulu**, lalu buktikan secara terpisah bahwa cache tetap hangat dan konteks turn pertama cukup akurat untuk melanjutkan pekerjaan.