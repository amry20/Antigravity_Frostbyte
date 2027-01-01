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
