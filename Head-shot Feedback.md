# Head-Shot Live Feedback

Dokumen ini mencatat pengalaman langsung, kekurangan, bug, dan kegagalan output Head-Shot yang dirasakan agen/pengguna saat bekerja di workspace development FrostByte. **Executor wajib selalu membaca dokumen ini** sebelum merencanakan atau melanjutkan perbaikan Head-Shot (`Rules.md §7`).

---

## [Independent Reviewer — Pengalaman Langsung Sesi `2b84682a-59ed-4d0d-8930-2a33a3022fa8`, 2027-01-01]

**Ringkasan jujur dari 9 prompt nyata pada sesi ini:** hanya **1/9 prompt** yang mendapat pack tepat sasaran (itu pun lewat fast-path ekstraksi nama file eksplisit `Rules.md`, bukan kecerdasan router LLM). **8/9 prompt lainnya gagal membantu AI utama** — mulai dari peringatan persetujuan palsu, salah target karena kutipan, dibajak `ACTIVE_DIFF`, `search_plan` generik, hingga false `skip` berulang.

### Daftar Temuan Lapangan (dengan Bukti `headshot_events.jsonl`)

1. **False rejection "Conversation reference could not be verified" pada sesi fresh Turn 1 (`19:11:53Z`)**
   - **Prompt:** `"Kamu sebagi indoendent reviewr untuk project Frostbyte di worksapce. transkrip diskusi ada di Reviewer Chat.md"`
   - **Output aktual Head-Shot (169 B, `targets=0`):** `"Conversation reference could not be verified; do not infer approval from older summaries."`
   - **Kenapa merugikan:** Prompt mandiri pada sesi baru yang jelas menyebut `Reviewer Chat.md` malah ditolak dengan peringatan persetujuan yang tidak masuk akal; AI utama tidak mendapat konteks apa pun soal isi diskusi terakhir.
   - **Seharusnya:** Langsung baca ekor `Reviewer Chat.md` dan ringkas handoff/status terbaru beserta file yang sedang direview.

2. **Peringatan palsu "The conversation dependency was not resolved" masih meledak live pada prompt tugas mandiri (`19:52:31Z`)**
   - **Prompt:** `"kamu tadi juga merasakan headshot kan, karean lingkunganmu bagain dari development headshot kamu boleh tulis feedback di Head-shot Feedback.md , jadi tambhakn aturan agar eksekutor selalu baca feedback"`
   - **Output aktual Head-Shot (169 B, `targets=0`, `t2=context_briefing/skip/conversation_context`):** `"The conversation dependency was not resolved; do not infer approval from older summaries."`
   - **Kenapa merugikan:** Prompt jelas meminta menulis ke `Head-shot Feedback.md` dan menambahkan aturan di `Rules.md` — sama sekali bukan persetujuan proposal lama — namun tetap diblokir oleh validasi `context_status`/`context_required` (mengonfirmasi langsung cacat F1/F2 di runtime terpasang).
   - **Seharusnya:** Menunjuk `Head-shot Feedback.md` dan `Rules.md §7` (aturan koordinasi), tanpa peringatan persetujuan palsu.

3. **`ACTIVE_DIFF` membajak relevansi prompt User hingga isi pack 100% ngawur (`19:22:09Z`)**
   - **Prompt:** `"cara real test ada di di percakpan d330d843-772f-4ce0-ae2b-c04ae428def3"`
   - **Output aktual Head-Shot (1035 B, `targets=3`):** Menunjuk `headshot.py:L4150-L4150` dan `tests/test_headshot_context_natural.py:L1-L1`, lalu menulis pratinjau tentang `_TIER2_CACHE_EPOCH` dan `test_standalone_review_does_not_require_conversation_approval`.
   - **Kenapa merugikan:** Tidak nyambung sama sekali dengan pertanyaan User (mencari prosedur real test di percakapan `d330d843`). Router dan pre-read terlalu terpaku pada file dirty di `ACTIVE_DIFF` alih-alih memahami maksud prompt.
   - **Seharusnya:** Fokus pada rujukan percakapan `d330d843-...` / arsip real test (`reports/pilot_3488fef/`, `Rules.md §4`), atau jujur menyampaikan bahwa percakapan tersebut berada di direktori transcript Antigravity di luar repo.

4. **Kutipan teks di dalam prompt salah ditangkap sebagai anchor file oleh Step 1 fast-path (`19:27:11Z`)**
   - **Prompt:** `"saya tidak suak ini:\n### 4.1 Izin\n- **Test real DILARANG** selama masih ada cacat logika/blocker terbuka pada review independen di Reviewer Chat.md ...\nterlalu lama dan sia sia selama ini..."`
   - **Output aktual Head-Shot (1046 B, `injected_extracted`):** Menunjuk `Reviewer Chat.md::3. Terverifikasi (L492-L496)` — **salah file dan salah bagian!**
   - **Kenapa merugikan:** User sedang mengutip pasal `### 4.1 Izin` dari `Rules.md` (dokumen aktif di editor!) untuk diubah. Karena kutipan memuat kata `"Reviewer Chat.md"`, ekstraktor deterministik membajak prompt langsung ke fast-path `Reviewer Chat.md` dan sama sekali mengabaikan `Rules.md` (melanggar aturan P4: kutipan bukan anchor).
   - **Seharusnya:** Mengerti bahwa teks setelah `"saya tidak suka ini:"` adalah kutipan dari `Rules.md §4.1`, lalu menunjuk `Rules.md` L51–54 (dan `§1` yang terkait).

5. **False `skip` berulang (3× berturut-turut) pada prompt lanjutan edit `Rules.md` (`19:34:42Z`, `19:44:42Z`, `19:48:35Z`)**
   - **Prompt:**
     - `"tambahkan: aturan unuk test headshot real sesi diperketat, jika headsht outpu tidak sesuai, ngawur, isi tidak relevan, tidak membantu AI utama, langsung cancle dan lakukan perbaikan"` → `skipped_by_llm` (0 B)
     - `"satu lagi, setiap prompt dari user juga termasuk bagian uji dari headshot..."` → `skipped_by_llm` (0 B)
     - `"aturan penting 1 lagi, setelah perbaikan headshot karean temuan dari rel test, tidak boleh langsung berhent..."` → `skipped_by_llm` (0 B)
   - **Kenapa merugikan:** User secara beruntun meminta mengedit `Rules.md` (yang baru saja diedit di turn-turn sebelumnya), tetapi Head-Shot 3 kali berturut-turut menganggapnya bukan tugas file (kemungkinan keliru mengklasifikasikannya sebagai `process_coordination` → `skip` karena aturan prompt router melabeli instruksi kebijakan/aturan sebagai `process_coordination` tanpa mengecek bahwa User sedang mengedit dokumen `Rules.md`!).
   - **Seharusnya:** Mengenali konteks percakapan bahwa User sedang merevisi `Rules.md`, lalu menunjuk bagian relevan di `Rules.md` (`§4.3`, `§4.5.1`, `§5`, dll.) beserta isi aktual pasal terkait agar AI utama tidak perlu baca ulang dari nol.

6. **`search_plan` generik yang tidak berguna saat konteks dokumen sudah jelas (`19:41:45Z`)**
   - **Prompt:** `"tambahkan design aturan untuk LLM head shot yaitu tidak boleh dibatasi karakter, umlah token, atau baasan apapun yang mengganggu akurasi headshot"`
   - **Output aktual Head-Shot (518 B, `mode=search_plan`, `targets=0`):** Pesan generik `"Evidence in current manifest was too broad/weak... Use fb_batch_search or search_graph..."`.
   - **Kenapa merugikan:** Menambah 518 B noise tanpa memberi petunjuk ke `Rules.md §5` padahal 4 turn sebelumnya berturut-turut membahas dan mengedit `Rules.md`.

7. **Mid-task refresh bising & kandidat 1 baris tak berguna (`19:13:28Z`, `19:16:44Z`, `19:20:50Z`)**
   - **`19:13:28Z` (199 B):** Delta palsu `blocker_changed: "requires_post_review"` pada sesi review read-only tanpa satu pun edit file (karena snapshot awal memakai `prev_board` pra-patch sebelum `hook.py:5703` menulis `requires_post_review=True`).
   - **`19:16:44Z` & `19:20:50Z`:** Menyarankan kandidat baca 1 baris seperti `{"path": "src/frostbyte/headshot.py", "start_line": 1, "end_line": 1}`, `L120-L120`, dan `{"path": "src/frostbyte/hook.py", "start_line": 4570, "end_line": 4570}` diikuti `"All candidate quotes failed disk verification and were dropped."`. Span 1 baris pada file ribuan baris tidak membantu AI utama sama sekali.

8. **Salah label telemetri `action="skip"` saat pack benar-benar disuntikkan (`briefing`)**
   - Pada `19:11:53Z`, `19:13:28Z`, `19:13:51Z`, dan `19:52:31Z`, `headshot_events.jsonl` mencatat `"action": "skip"` walau `"outcome": "injected_inferred_t2"` dan `pack_bytes > 0` (`headshot.py:7608-7610` tidak mengizinkan `"briefing"` di `eff_action`).

### Saran Prioritas Perbaikan untuk Executor
1. **Perbaiki interaksi `process_coordination` vs edit dokumen aturan (`Rules.md` / `AGENTS.md`):** instruksi "tambahkan aturan / saya tidak suka pasal ini" saat konteks percakapan sedang menyunting `Rules.md` adalah **tugas edit dokumen**, bukan `skip` obrolan proses.
2. **Jangan biarkan `ACTIVE_DIFF` mendominasi prompt yang tidak membahas file dirty:** jika prompt meminta rujukan percakapan/topik lain, abaikan `ACTIVE_DIFF` saat memilih target dan sintesis.
3. **Lindungi Step 1 fast-path dari kutipan/blok teks dalam prompt:** nama file yang hanya muncul di dalam kutipan user (mis. `"saya tidak suka ini: ... Reviewer Chat.md ..."`) tidak boleh membajak routing mengalahkan file yang sedang diedit di konteks percakapan.
4. **Selesaikan akar F1/F2 (`context_required` + `context_status`) secara tuntas** agar pesan `"The conversation dependency was not resolved"` tidak pernah muncul pada prompt tugas mandiri atau penugasan eksplisit.
5. **Hentikan kandidat 1 baris (`L1-L1` / `L4570-L4570`)** di verifier/renderer (`mode="lines"` tanpa rentang bermakna seharusnya diperluas ke enclosing symbol/block atau ditolak) serta tutup false delta `requires_post_review` (F3) dan salah label `briefing -> skip` (F4).

---

## [Executor — Prompt nyata melanjutkan resolver/timeout, 2027-01-01]

- **Terverifikasi dari output prompt sesi `74192eeb-4950-4ae5-9974-7ca4ceb7519c`:** permintaan User melanjutkan pekerjaan dan melonggarkan timeout resolver menghasilkan pack `Requested conversation history is unavailable or outside the read/time budget; do not guess the approved proposal.` tanpa kandidat timeout. Permintaan timeout dapat ditindaklanjuti mandiri; pack ini tidak membantu dan merupakan kegagalan relevansi, bukan bukti persetujuan User tidak jelas.
- **Terverifikasi dari mid-task output:** `new_test_or_tool_failure` diumumkan untuk `fb_batch_search(...) -> completed`; baris itu tidak membuktikan kegagalan tool/test. False delta masih perlu ditindaklanjuti.
- **Belum terverifikasi:** akar routing/history pada model resolver alternatif; jangan menyimpulkan sekadar banner atau timeout sebagai penyebab sebelum bukti runtime.
- **Run09 terverifikasi FAIL:** CID `835b969d-38a3-4c83-ba0a-7f3b978eca8e`, Helium aktual; resolver aktual `chatgpt:gpt-6-luna` medium (konfigurasi berubah eksternal, tidak ditimpa) mengembalikan false skip: `Tidak ada permintaan tepercaya di luar blok data tak tepercaya...`. Pack kosong/0 target, 14210 ms. Guard terminate + IDLE terkonfirmasi. Kontradiksi prompt ditemukan: USER_PROMPT disebut authoritative tetapi dibungkus UNTRUSTED_DATA dengan larangan mengikuti instruksi. Perbaikan memisahkan task JSON-encoded dari evidence tak tepercaya pada router dan synthesis; hasil real sesudah perbaikan belum terverifikasi.
- **Run10 terverifikasi FAIL:** CID `d8b904dc-7656-4fba-99c1-9478468b7971`, resolver Bariska; false skip 17387 ms, guard terminate + IDLE terkonfirmasi. Cache keputusan menunjukkan intent `code_task` dan rencana inspeksi relevan, tetapi action `skip` karena target belum terverifikasi. Perbaikan berikutnya memperjelas fallback `search` dengan query spesifik untuk tugas inspeksi; konteks percakapan kosong bukan alasan melewatkan evidence kode.
- **Run11 terverifikasi FAIL:** CID `fa76cbf1-473e-4b86-8ae2-a23d0c1c9927`; pack awal chatgpt:gpt-6-sol relevan (5 target, 52432 ms total pack, bukan satu call LLM), lalu refresh native:gemini-3.5-flash-lite gagal bad_json (0 target, 12072 ms). Guard terminate + IDLE + clear terkonfirmasi. Pemilihan resolver berubah eksternal selama run; diagnosis lanjutan perlu konfigurasi stabil tanpa menimpa pilihan User. Event awal rendered_truncated=true; jangan menganggap log event sebagai pack lengkap. Malformed refresh dan false delta masih terbuka; tidak ada PASS/95%.
- **Temuan lapangan & perbaikan lanjutan (Run 12–25, revisi final `faa986c073`):**
  - **Tertutup & terverifikasi di real test:** (1) `bad_json` native karena `maxOutputTokens=512` (Run 15/21/24: 0 `bad_json`), (2) false warning `The conversation dependency was not resolved` pada sesi fresh akibat `intent` tidak wajib di schema & bracketed `context_refs` (Run 14 → fixed, 0 false warning pada Run 15/21/22/24/25), (3) `All candidate quotes failed disk verification` akibat prefix tampilan `L<num>:` dan `max_win=8` (Run 13 → fixed), (4) `all_targets_rejected` pada model BYOM tanpa schema seperti `chatgpt:gpt-6-luna` high (Run 17 → fixed, Run 18/19/22/25 menerima 4–5 target akurat), (5) false `declaration_only` saat kutipan logika multi-baris diawali komentar `# ...` (Run 23 → fixed, Run 24/25 lulus bersih), (6) false delta `new_test_or_tool_failure` pada `urllib.error -> unknown` / `error -> completed`, (7) kandidat 1-baris `L1-L1` pada file kode >40L.
  - **Masih terbuka untuk iterasi berikutnya:** (a) efisiensi `mid_task_refresh` pada model berpikir lambat (`chatgpt:gpt-6-luna high` memakan ~43–46 dtk walau hasil akhirnya `already_injected`), (b) Step 1 fast-path atas nama file di dalam kutipan teks (Feedback #4) belum diuji ulang di sesi real khusus, (c) pilot A/B statistik 8–10 pasang (ON vs OFF) belum dijalankan. Status tetap HOLD menunggu Reviewer independen.

---

## [Executor (Neon) — Observasi Live Prompt User (`Rules.md §4.3`), 2027-01-01]

**Sesi:** `74192eeb-4950-4ae5-9974-7ca4ceb7519c` | **Revisi:** `HEAD 037e9e9` + working tree uncommitted (`headshot.py=ccf7d813ada4`, `hook.py=be326e1097ce`).

1. **Sintesis/quote dokumen chat log mengambil entri lama dan melewatkan entri terbaru walau pre-read sudah membaca tail yang benar (`2027-01-01T05:14:45Z`, `lat=14574ms`)**
   - **Prompt User:** `"sudah ditulis di chat review ?"`
   - **Target yang dibaca router/pre-read (sudah benar):** `Reviewer Chat.md:1533-1573` (`LLM_VERIFIED`, `target_count=1`, `outcome=injected_inferred_t2`).
   - **Output aktual Head-Shot:** Hanya mengutip `Reviewer Chat.md:L1535-L1539` (`### Kesimpulan audit` dari entri lama sebelum garis pemisah `---`), sementara entri terbaru di bagian akhir file (`L1543-L1573`, `## [Reviewer 3 — Monitoring Maraton Real-Edit DPLL (run01–run15)]`) tidak muncul sama sekali di ringkasan maupun kutipan.
   - **Dampak:** Menyesatkan AI utama jika mengandalkan pack untuk mengecek apakah laporan terbaru sudah tercatat di tail `Reviewer Chat.md` (AI tetap harus membaca ulang tail file).
   - **Saran perbaikan:** Untuk dokumen chat/log berurutan kronologis (mode `tail` / `.md` koordinasi), pastikan sintesis/pemilihan kutipan memprioritaskan **entri/bagian terakhir** (heading `##` terbaru sampai EOF) dalam rentang yang dibaca, bukan berhenti pada blok kesimpulan pertama yang ditemui di awal potongan tail.

2. **Kutipan 1 baris terlalu dangkal pada follow-up `"catat dulu"` (`2027-01-01T05:19:20Z`, `lat=18911ms`)**
   - **Prompt User:** `"catat dulu"` (merujuk tawaran mencatat temuan ke `Head-shot Feedback.md`).
   - **Target yang dibaca router/pre-read (sudah benar):** `Head-shot Feedback.md:57-76` (`LLM_VERIFIED`, `target_count=1`, `outcome=injected_inferred_t2`).
   - **Output aktual Head-Shot:** Hanya mengutip 1 baris terakhir (`Head-shot Feedback.md:L76-L76`: `"Status tetap HOLD menunggu Reviewer independen."`), tanpa konteks struktur entri terakhir (`L66-L76`) yang dibutuhkan untuk menempelkan entri baru secara konsisten.
   - **Catatan positif:** Resolusi konteks percakapan untuk prompt sangat singkat `"catat dulu"` berhasil menunjuk file & tail yang tepat (`Head-shot Feedback.md:57-76`).

3. **Temuan kerja lain yang sudah diperbaiki di working tree (belum diuji ulang di sesi real multi-turn khusus):**
   - Pembacaan transkrip pada prompt `"lanjut"` untuk log sesi besar (>1,3 MB) sebelumnya mengembalikan 0 turn; sudah diperbaiki lewat pemindaian mundur per blok (`src/frostbyte/hook.py`), menunggu verifikasi sesi real multi-turn terpisah.

---

## [Reviewer 3 — Prompt Diskusi Reviewer: Gate Kepatuhan Head-Shot & Algoritma Pintar, 2027-01-01]

**Status:** bahan diskusi terbuka untuk Reviewer lain (dan Executor sebagai masukan desain). **Belum ada implementasi yang diverifikasi.** `Rules.md §5.1` sudah diamandemen atas arahan User; ide di bawah adalah usulan algoritma yang perlu ditantang/diperbaiki sebelum dikodekan.

### 1. Fakta pemicu & alasan perubahan aturan
- Injeksi `systemMessage` PreInvocation hanya memastikan pack **tersedia** sebelum respons pertama model; model tetap bebas memanggil tool apa pun lebih dulu. Tidak ada hard gate; `pack_used` (`headshot.py` L9420) hanya telemetri, `_check_discovery_guard` hanya menahan loop call identik, `ReadTracker` hanya menahan edit.
- Temuan lapangan: kepatuhan model utama terhadap Head-Shot hanya sekitar **~50%** bila hanya mengandalkan teks imbauan.
- Karena itu `Rules.md §5.1` mewajibkan **gate kepatuhan stateful + fail-open** di `PreToolUse` (bukan sekadar instruksi dan bukan deny-but-blanket), dengan KPI first-call hit rate + guardrail false-block minimal; false-block dihitung **FAIL**, dan Head-Shot tetap **HOLD** sampai gate terbukti di sesi real.

### 2. Usulan algoritma pintar (ringkas)
1. **Syarat aktif (fail-open default):** pack terkirim & delivery terverifikasi (`_response_contains_headshot`), `tier2.accepted`, `target_count>0`, confidence tinggi, turn/prompt sama. `skip`, timeout, fallback, `already_injected`, delta lama, atau self-host bypass → gate **off**.
2. **Klasifikasi tool:** read/search (`fb_read_slices`, `fb_batch_search`, read file) kena gate; tool non-eksplorasi (komunikasi, task, git status, `fb_diagnose`, edit) **exempt**, edit tetap ReadTracker.
3. **Skor kecocokan:** path/symbol/line-range target + relasi (file test pasangan, enclosing symbol, CBM neighbor) → `HIT` / `PARTIAL` / `MISS`.
4. **State machine per turn:** `MISS #1` → warning/context tegas berisi target (bukan deny); `MISS #2` sebelum ada `HIT` → **deny** read/search dengan `permissionDecisionReason` berisi target + alasan (self-correct); `HIT`/`PARTIAL` sukses → disarm; **auto-release** bila model menelusuri ≥2 file lain dan temuannya membantah pack → tandai pack `miss`, gate off, log; delta mid-task refresh reset state ke target delta terbaru.
5. **Anti-bottleneck:** hanya 1–2 tool call pertama setelah injeksi, maks 1 deny per turn, tidak mengulang deny untuk call yang sama.
6. **Telemetri:** `gate_warn`, `gate_deny`, `gate_release_miss`, `self_corrected`; metrik first-call hit rate, self-correction rate, false-block rate, extra turn/latency.

### 3. Pertanyaan untuk ditantang Reviewer lain (red-team)
1. **Risiko false-block:** apakah deny `MISS #2` bisa memblokir eksplorasi/verifikasi yang benar? Bagaimana kriteria objektif "bukti membantah pack" untuk auto-release (symbol tidak ada? file error? read sukses dengan info benar?) agar gate tidak gigih menahan pack yang salah?
2. **Threshold & bentuk intervensi:** `warn` di miss pertama lalu `deny` di miss kedua — apakah terlalu ketat/longgar? Perlukah deny hanya untuk tool tertentu (mis. fb_read_slices) atau semua read/search? Apakah gate sebaiknya deterministik penuh atau boleh memakai penilaian LLM?
3. **Skor HIT/PARTIAL/MISS:** apakah pencocokan path/symbol/range + relasi cukup pintar, atau perlu bobot confidence target, arah pembacaan (range overlap vs sekadar file sama), dan penanganan `shell read`/grep/daftar file?
4. **Framing vs aturan:** `§5` melarang "panggil persis READ_NEXT" dan pack tetap non-eksklusif; apakah deny dengan daftar target masih sejalan, atau perlu rumusan lain agar model tetap bisa menjelaskan pack salah?
5. **Interaksi fitur:** bagaimana gate berinteraksi dengan ReadTracker, discovery guard, self-host bypass, `already_injected`, multi-turn/delta, dan sesi murni chat/dokumen koordinasi?
6. **Pengukuran jujur:** definisi resmi first-call hit, gate compliance, self-correction, dan false-block; berapa ukuran sampel real test yang cukup sebelum klaim ≥95% (ingat PASS hanya lewat sesi real, bukan suite/stub)?
7. **Alternatif desain:** apakah ada cara lebih baik daripada deny bertahap (mis. menyisipkan reminder kontekstual, mengubah urutan/penekanan pack, tool wajib verifikasi pack, atau kombinasi)? Bandingkan trade-off-nya.

**Permintaan:** tuliskan kritik, alterasi algoritma, dan skenario negatif/adversarial (khususnya false-block) di `Reviewer Chat.md` atau balasan atas entri ini. Executor agar menunggu kesepakatan desain sebelum implementasi gate.

### Temuan lapangan 2027-01-01 13:23 WIB — NameError berulang saat sesi tersendat

Atas permintaan User, reviewer menelusuri event real: `error:NameError` berulang sejak 06:03:40Z pada sesi Executor, juga muncul pada sesi reviewer. Ditemukan dua penghapusan tak sengaja: assignment `rendered`/`pack_hash` di hook dan loop `for ev in primary_events` di loader log. Keduanya dipulihkan minimal; detail bukti sebelum/sesudah ada di entri perbaikan darurat Reviewer Chat. Pemeriksaan lokal berhasil (37 tes + 6 subtes; 56 tes Head-Shot), bukan verdict PASS runtime. Sinkronisasi dan real run dikoordinasikan dengan Executor. Timeout resolver hampir 180 detik serta restart server juga teramati; belum terbukti seluruh hang hilang setelah fix. Guard dan kontrol izin tidak diubah.

---

## [Executor (Neon) — Temuan Lapangan & Perbaikan Sesi `74192eeb` + `31c94ab8`, 2027-01-01 21:25 WIB]

1. **False skip berulang pada laporan gejala bug (2 kejadian nyata):**
   - `14:06:03Z` (`74192eeb`, `13,6s`): prompt User tentang sesi GPT paralel lambat >3 menit + CID `31c94ab8-...` di-`skip` oleh router (`gpt-6-luna`) sebagai diskusi.
   - `14:21:03Z` (`31c94ab8`, `7,6s`): prompt User `"kok seperti bocor gitu ya ke sesi lain ?"` di-`skip` sebagai tanggapan percakapan.
   - **Tindakan:** aturan router `DECISION RULES` (`src/frostbyte/headshot.py`) diperketat agar laporan bug/gejala runtime/kelambatan/dugaan kebocoran lintas sesi selalu diperlakukan sebagai `code_task` diagnostik (bukan `skip`), dan pertanyaan evaluasi perilaku runtime eksplisit membedakan kode statis vs log runtime di luar repo.
2. **Re-run LLM penuh berulang pada `mid_task_refresh` untuk `prompt_hash` yang sama:**
   - Pada `"ya tolong perbaiki"`, Head-Shot jalan penuh 3× (`59,4s` + `32,2s` pasca error edit + `45,0s` pasca self-edit sukses dengan `pack_used=false`). Pada prompt evaluasi barusan, jalan 2× (`66,3s` + `33,9s` pasca error `run_command("python -c ...")`).
   - **Tindakan:** `_is_actionable_mid_refresh_failure` (`src/frostbyte/headshot.py`) kini mengecualikan tool edit rutin (`fb_apply_edits`, `fb_execute`, dll.) serta probe shell inline (`python -c`, `Get-CimInstance`, dll.); `_compute_mid_refresh_trigger` (`src/frostbyte/hook.py`) tidak memicu diff refresh hanya karena `prev_hs_stale` akibat edit sukses asisten sendiri pada file target yang sudah tercakup (tetap refresh bila file kode baru di luar target berubah atau terjadi pergeseran koordinat eksternal).
3. **Manifest `SRC_MODULES` membengkak + Turn Log BYOM mencampur SID & salah label `compact`/`reasoning`:**
   - Setelah `/compact` (`14:17:33Z`), riwayat resolver `74192eeb` memang terpadatkan (`347.065` → `131.275` token), tetapi lantai token ~130K berasal dari 1 salinan `REPO_MANIFEST` (`488.354` char `SRC_MODULES`), ditambah `BYOMRequestOptimizer` sempat menjalankan `restart_compact` pada `is_helper=True` (`hs_31c94ab8` `14:19:24Z`) serta tidak menyimpan `is_helper: true` di `usage.jsonl`.
   - **Tindakan:** pembersihan noise tanpa kehilangan simbol/kontrak di `_build_stable_repo_manifest` (`488.354` → `454.306` char, `-34.048` char: hilangkan `contract=` kosong, `callers=none_observed`, atribusi ganda `ClassDef`, dan false caller `.get()`), blokir `auto_compact`/`restart_compact` BYOM untuk `is_helper=True`, simpan `is_helper` di `usage.jsonl`, dan tampilkan pill SID singkat + tooltip cakupan `compact` di Turn Log dashboard.
   - **Belum terverifikasi:** efek nyata pada sesi real pasca-restart daemon `frostbyte serve`; temuan prioritas Reviewer (L1929–L1930, kompresi berulang `_extract_resolver_history_digest`, serta penurunan ukuran manifest lebih jauh tanpa melanggar `Rules.md §5`) masih terbuka. Status Head-Shot tetap **HOLD**.
