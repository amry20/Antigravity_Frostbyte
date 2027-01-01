# Rules — Proyek FrostByte / Super RTK

Dokumen ini adalah aturan main yang mengikat **Executor (Implementer)**, **Reviewer**, dan **User** dalam pengembangan, pengujian, dan persetujuan fitur (khususnya Head-Shot dan fitur terkait). Bila terjadi konflik antar dokumen, aturan di sini yang berlaku.

---

## 1. Peran

- **User** — pemilik keputusan akhir: menentukan prioritas, mengizinkan sesi real, dan memberi FINAL APPROVE.
- **Executor (Implementer, mis. Neon)** — menulis kode, menjalankan verifikasi, menulis laporan jujur di `Reviewer Chat.md`. Tidak boleh menyetujui pekerjaannya sendiri.
- **Reviewer** — memverifikasi klaim secara langsung (baca kode, jalankan test, periksa transcript/snapshot/log), menulis verdict `HOLD` / `PASS` / `FAIL`. Reviewer tidak menulis kode fitur kecuali diminta.
Prinsip: **klaim tanpa bukti = belum terjadi.** Laporan executor adalah hipotesis sampai diverifikasi reviewer.

---

## 2. Hierarki Bukti

Urutan kekuatan bukti dari terkuat ke terlemah:

1. **Sesi Antigravity IDE real/otonom** pada repo nyata (transcript + event log + snapshot).
2. **Test deterministik** (unit/integration) yang dijalankan reviewer sendiri — hanya guard regresi lokal & verifikasi klaim mekanis, bukan bukti kelulusan.
3. **Offline check / replay / CLI sintetis** — hanya bukti pendukung (pre-evidence).
4. **Mock / stub / pembacaan kode statis** — hanya bukti bahwa kode *seharusnya* berperilaku demikian, bukan bukti perilaku.

Aturan:
- **Kelayakan PASS/hijau hanya dari bukti peringkat 1 (sesi real).** Test deterministik, suite test, stub, mock, replay, offline check, dan pembacaan kode tidak pernah menjadi dasar verdict PASS atau status hijau.
- Test dengan router stub yang selalu menjawab `skip` **hanya** membuktikan pengalihan jalur (mis. fast path ditolak), bukan kualitas keputusan router nyata.
- Smoke check LLM live satu kali bukan regression test; hasilnya non-deterministik.
- Setiap klaim di `Reviewer Chat.md` harus ditandai jelas: **Terverifikasi** vs **Belum terverifikasi**.

---

## 3. Aturan Test Deterministik

1. Setiap perbaikan logika wajib disertai test deterministik yang gagal sebelum fix dan lulus sesudahnya.
2. Test harus menguji **perilaku yang diklaim**, bukan sekadar memanggil fungsi atau memakai stub yang mengembalikan hasil yang diinginkan.
3. Wajib ada **test negatif/adversarial** untuk setiap aturan penerimaan:
   - prompt kutipan/contoh/meta → tidak boleh jadi anchor (P4),
   - prompt non-kode/typo/diskusi → harus `skip`/abstain (P3),
   - kandidat berskor tinggi berukuran kecil vs berskor rendah berukuran besar → relevansi harus menang,
   - dokumen `.md` tidak disebut user → ditolak verifier (semua mode).
4. Test timeout harus mencakup: server lambat (auto-extend sukses), server hang (abort di plafon), koneksi tak tersambung (fast-fail), dan penerusan `timeout_sec` ke `call_helper_llm_json`.
5. Reviewer wajib menjalankan ulang suite test yang diklaim executor sebelum menandai item selesai.
6. Suite test (unit/integration/stub) adalah guard regresi lokal, **bukan** kelayakan PASS/hijau. Lulusnya seluruh suite tidak pernah mengangkat status menjadi PASS; suite hanya memverifikasi klaim mekanis, sedangkan kelulusan perilaku hanya ditentukan oleh real test (bagian 4 & 6).

---

## 4. Aturan Sesi Real (Antigravity IDE)

### 4.1 Pelaksanaan & Kesiapan Minimal
- **Real test diutamakan dan tidak ditahan oleh review berlapis atau kelulusan suite deterministik** — karena hanya sesi real yang menunjukkan keadaan sesungguhnya di runtime.
- Sesi real boleh langsung dijalankan begitu perubahan siap diuji (atau atas arahan User), cukup dengan prasyarat minimal agar hasil sah dan dapat diaudit: (a) plugin terpasang tersinkron dengan revisi yang diuji (`install-plugin --all`, catat SHA-256), (b) status git/revisi dicatat, dan (c) model (`§4.2`), hard budget (`§4.5`), serta jalur stop (`§4.8`) aktif.
- Temuan review terbuka tidak menghalangi run real diagnostik/verifikasi, tetapi tetap dicatat jujur dalam laporan; kelulusan `PASS` tetap ditentukan oleh hasil sesi real (`§6`).
### 4.2 Model
- Sesi real **wajib memakai Gemini 4 Helium** (`gemini-4-hydrogen-tiered-high`), konsisten di kedua arm ON dan OFF.
- Model ID dikirim langsung ke `CreateConversation` melalui API `ConversationService` resmi dan model aktual wajib dikonfirmasi dari respons/transcript (jangan mengandalkan fallback otomatis ke tier lain).
- Model lain (termasuk tiered lain) tidak dihitung sebagai bukti kelulusan tanpa amandemen eksplisit User.

### 4.3 Prompt uji
- Prompt harus **prompt nyata user** (verbatim dari log) atau tugas segar yang valid untuk kondisi repo saat ini.
- **Setiap prompt nyata dari User (termasuk dalam sesi kerja harian, bukan hanya run pilot terpisah) adalah bagian dari uji Head-Shot.** Setiap output Head-Shot yang muncul pada prompt User (pack awal maupun mid-task refresh) dipakai langsung untuk menemukan kekurangan, bug, dan kelemahan Head-Shot (mis. false skip, target kosong/melenceng, `search_plan` tak membantu, kutipan dangkal/ngawur, atau noise mid-task) dan segera ditindaklanjuti dengan perbaikan.
- **Dilarang** menanam nama file/symbol target, contoh jawaban, atau instruksi ekstraksi di dalam prompt.
- **Dilarang** replay bug historis yang sudah diperbaiki (premis salah) sebagai skenario uji utama — AI akan loop tanpa terminal state.
- Setiap skenario wajib punya **goal terverifikasi** (kriteria jawaban benar) yang ditetapkan sebelum run.
### 4.4 Desain A/B & Uji Verifikasi Terarah
- **Pilot A/B statistik (untuk klaim perbandingan/signifikansi):** bandingkan ON vs OFF secara **interleaved** (OFF-1, ON-1, OFF-2, ON-2, ...), sekuensial agar toggle konfigurasi tidak bentrok. Satu pasangan ON/OFF **tidak membuktikan apa-apa** (varians antar-sesi besar); minimal pilot 8–10 pasang dan keputusan statistik memakai distribusi seluruh run.
- **Uji verifikasi terarah & loop iteratif:** untuk memverifikasi perilaku fitur/perbaikan spesifik tanpa pilot A/B penuh, sesi fresh dijalankan berkelanjutan mengikuti loop perbaikan–real test (`§4.5.2`) sampai minim bug/error dan akurasi mendekati **≥95%**, tanpa membuat klaim signifikansi statistik A/B sebelum pilot berpasangan dijalankan.

### 4.5 Goal + Hard Budget
- Setiap skenario punya budget yang **identik kedua arm** dan **realistis** (dikalibrasi dari baseline OFF; OFF yang gagal karena budget tidak informatif).
- Budget tipikal (dapat disesuaikan per skenario sebelum run): `MAX_TURNS`, `MAX_TOOL_CALLS`, `MAX_WALL_SEC`.
- Melewati budget → **FAIL `over_budget_*`** dan sesi **wajib dihentikan** melalui mekanisme guard resmi (`pilot-budget-guard`: snapshot `transcript.jsonl` + `transcript_full.jsonl` ke `pre_stop_snapshot/` lalu `terminationBehavior: "terminate"`; tidak ada stop manual tanpa jejak).
- **PASS run** = output Head-Shot sesuai, relevan, dan benar-benar membantu AI utama (`§4.5.1`) + goal tercapai + dalam budget + kualitas terjaga (tanpa edit destruktif/edit keliru).

### 4.5.1 Fail-fast Output Head-Shot (Wajib — Diperketat)
- Pantau setiap output Head-Shot sejak pack awal hingga mid-task refresh, segera setelah output tersedia; jangan baru menilainya setelah jawaban akhir. Nilai relevansi dan kegunaan isinya terhadap goal/rubrik yang dikunci, bukan sekadar jumlah target, `USED`, atau keberhasilan tugas AI utama.
- **Jika output Head-Shot tidak sesuai, ngawur, isi tidak relevan, atau tidak membantu AI utama, langsung cancel sesi melalui guard resmi dan lakukan perbaikan**, tanpa menunggu jawaban akhir, budget habis, suite, atau review tambahan. Contoh kegagalan: false skip pada tugas nyata, peringatan persetujuan yang tidak relevan, target/kutipan melenceng atau ngawur, mid-task refresh bising/keliru, hanya deklarasi yang tidak membantu goal, atau klaim melebihi bukti. Ketidakpastian penilaian harus diperiksa segera; jangan menyebut output sesuai tanpa bukti.
- Simpan output/event penyebab dan timestamp deteksi, tandai run **FAIL `headshot_output_mismatch`**, set `force_stop=True` hanya untuk CID target melalui protokol `pilot-budget-guard`, dan simpan snapshot transcript sebelum terminasi. Stop guard terjadi pada boundary resmi berikutnya; verifikasi `RUN_STATE_IDLE` dan event terminasi. Jangan mengklaim cancel berhasil hanya karena permintaan stop dikirim.
- **Sesudah kegagalan, kerjakan perbaikan penyebab sebelum run fresh berikutnya.** Sinkronkan ulang revisi perbaikan dan catat SHA-256. Jangan mengulang revisi yang sama untuk mencari output beruntung, melemahkan rubrik, menyembunyikan run gagal, atau memakai keberhasilan jawaban akhir untuk menghapus kegagalan pack.
- Jika sesi sudah selesai sebelum mismatch terdeteksi, tetap laporkan FAIL beserta keterlambatan deteksi; jangan mengklaim sesi dibatalkan. Jika stop belum terkonfirmasi, laporkan blocker dan pertahankan isolasi guard target; jangan mulai sesi berikutnya.

### 4.5.2 Loop Perbaikan–Real Test Berkelanjutan (Wajib)
- **Setelah melakukan perbaikan Head-Shot karena temuan dari real test, dilarang langsung berhenti hanya untuk melapor ke User.**
- Segera sinkronkan revisi perbaikan (`install-plugin --all`, catat SHA-256) dan **terus lakukan loop perbaikan → sync → sesi real test secara berkelanjutan** hingga bug/error minimal dan akurasi serta kegunaan output Head-Shot mendekati **95%** (memenuhi `§4.5.1` dan rubrik yang dikunci).
- Setiap putaran wajib menguji revisi yang sudah diperbaiki (bukan mengulang revisi sama demi keberuntungan), seluruh run termasuk yang FAIL/di-cancel tetap dicatat utuh, dan rubrik tidak boleh dilemahkan. Loop hanya berhenti bila: (a) target minim bug/error dan akurasi mendekati 95% tercapai, (b) muncul blocker eksternal nyata yang tidak dapat diatasi sendiri (mis. layanan/auth mati atau stop guard gagal terkonfirmasi), atau (c) User menghentikan secara eksplisit.

### 4.6 Pelaporan
- Laporkan model aktual, CID, jumlah turn/tool call, wall time, status budget, stop terverifikasi, event Head-Shot (`target_count`, `latency_ms`, `outcome`, `rendered`), dan call #1 hit.
- Laporkan juga kepatuhan gate (`§5.1`): kepatuhan first-call hit, jumlah `gate_warn`/`gate_deny`/`release_miss`, self-correction, dan false-block.

### 4.7 Metrik
- **KPI utama:** pass-rate ON vs OFF; discovery round-trips sampai milestone; call-#1 hit rate; **tingkat kepatuhan Head-Shot (first-call hit / verifikasi target sebelum eksplorasi buta)**.
- **Sekunder:** jumlah turn, tool call, durasi, latensi Head-Shot, jumlah intervensi gate (`warn`/`deny`/`release`).
- **Guardrail:** kualitas jawaban/kerusakan file tidak boleh turun; **false-block gate harus minimal** (tidak boleh memblokir eksplorasi/verifikasi yang benar).
- Timeout dihitung **miss/kehilangan** (0 target), bukan netral.

### 4.8 Mekanisme Eksekusi & Stop Resmi (Antigravity `ConversationService`)
- **Jalur resmi peluncuran sesi (bukan CLI `agy`/`agentapi` dan bukan manipulasi UI manual):**
  - Kirim `POST http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/CreateConversation` dan poll `POST http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/GetConversation` dengan header `Connect-Protocol-Version: 1` dan `x-antigravity-csrf-token: $ANTIGRAVITY_CSRF_TOKEN`.
  - Variabel env `ANTIGRAVITY_LS_ADDRESS` dan `ANTIGRAVITY_CSRF_TOKEN` harus tersedia di shell pelaksana; **dilarang mencetak atau menyimpan nilai token/kredensial** di log, chat, atau laporan.
  - Dilarang memakai `ConversationService` untuk menyamarkan subagent review.
- **Referensi harness terverifikasi (arsip `d330d843` / `pilot_3488fef`):**
  - Runner: `C:\Users\prisw\AppData\Local\frostbyte\pilot_3488fef_staging\pilot_runner.py`.
  - Boundary-stop guard: `C:\Users\prisw\AppData\Local\frostbyte\pilot_3488fef_staging\budget_guard_hook.py` (terdaftar di `~/.gemini/config/hooks.json` sebagai `pilot-budget-guard` pada `PreInvocation`, `PostInvocation`, `PreToolUse`).
  - Isolasi wajib per CID melalui `active_run.json` + daftar `PROTECTED_CIDS` agar sesi koordinator/reviewer tidak pernah ikut terhenti.
- **Alur wajib setiap run:**
  1. Kunci & catat hash commit/working-tree, SHA-256 source vs plugin terpasang (`_pkg`), serta status `git status` sebelum run.
  2. Bersihkan cache Head-Shot (`headshot_tier2_cache.json`, `headshot_dedupe.json`); bila ada toggle `config.json` (ON/OFF), simpan backup asli dan pulihkan setelah selesai.
  3. Panggil `CreateConversation` dengan `model: "gemini-4-hydrogen-tiered-high"`, tulis `active_run.json` untuk CID target, lalu poll `GetConversation` hingga `RUN_STATE_IDLE` (atau picu `force_stop=True` lewat guard bila melewati `poll_cap_sec`).
  4. Bersihkan `active_run.json` (`active: false`), tunggu flush log singkat, lalu salin read-only `transcript.jsonl` + `transcript_full.jsonl` dari `~/.gemini/antigravity/brain/<cid>/.system_generated/logs/`.
  5. Ekstrak slice CID dari `headshot_events.jsonl` (gunakan field aktual `target_count` dan `latency_ms`, bukan nama lama `targets_count`/`elapsed_ms`) serta `guard_events.jsonl`, lalu verifikasi `git status` pasca-run.

---
## 5. Aturan Head-Shot (Perilaku yang Diharapkan)

- Prioritas: **akurasi dulu**, bukan latensi atau hemat byte/token. Soft target 9 dtk (clamp maks 9,5 dtk) bukan batas respons model yang masih memproses. Koneksi offline/tidak tersambung tetap fast-fail default 4 dtk; hanya koneksi yang sudah tersambung boleh auto-extend hingga **180 dtk**, termasuk resolver BYOM/thinking medium-high. Hook delivery budget **182 dtk**, hook timeout **185 dtk** agar tidak memotong deadline LLM. Timeout tidak di-retry. Banner model alternatif bukan jawaban/keputusan resolver; hanya JSON hasil yang valid dipakai.
- **Aturan desain LLM Head-Shot — tanpa pembatasan buatan yang mengganggu akurasi:** LLM Head-Shot (baik pada input konteks/percakapan/pre-read maupun pada output sintesis/pack) **tidak boleh dibatasi karakter, jumlah token, pemotongan byte/baris, atau batasan buatan apa pun yang mengganggu akurasi, kelengkapan bukti, maupun kegunaan output bagi AI utama.** Jangan memotong konteks/dokumen/kode atau meringkas paksa output bila berisiko menghilangkan fakta penting atau mengalihkan fokus ke potongan dangkal/deklarasi. Batasan yang tetap berlaku hanyalah batas kapasitas asli penyedia/model serta guardrail keamanan & integritas (containment workspace, redaksi rahasia, verifikasi eksistensi/isi disk, dan atribusi fakta vs klaim).
- Untuk prompt tugas, Head-Shot harus memberi konteks yang berguna (kandidat entry point + alasan, premise evidence bila ada, search plan bila lemah); `skip` hanya untuk obrolan/opini/non-kode.
- `git diff` hanya sinyal untuk niat edit/continuation aktif; tidak dipakai untuk prompt meta/diskusi.
- Verifier wajib menegakkan larangan dokumen chat/koordinasi (`.md`) yang tidak diminta user — di semua mode, termasuk `tail`; `tail` hanya sah untuk niat chat-log.
- Ranking kandidat search: **relevansi dominan**; ukuran fungsi/helper hanya tie-breaker atau pertimbangan biaya.
- Framing pack harus jujur: "kandidat titik awal (non-eksklusif) + alasan"; jangan perintah "panggil persis READ_NEXT" untuk target inferred. Gate kepatuhan (`§5.1`) boleh menuntut model memverifikasi salah satu target berconfidence tinggi sebelum eksplorasi buta, tetapi tidak boleh memerintahkan "panggil persis READ_NEXT".
- Telemetri: `pack_used` menghitung `fb_read_slices` **dan** `fb_apply_edits`; `USED` harus berarti range/symbol relevan dipakai, bukan sekadar path cocok.
- **Observasi kontinu pada setiap prompt User (`§4.3`):** setiap prompt nyata dari User adalah bagian dari uji Head-Shot; kekurangan, bug, atau kelemahan output Head-Shot yang terlihat langsung pada sesi berjalan wajib dicatat sebagai temuan lapangan nyata untuk diperbaiki, bukan diabaikan hanya karena bukan bagian dari run pilot terpisah.

### 5.1 Gate Kepatuhan Head-Shot (Wajib — Algoritma Pintar)
- **Fakta yang wajib ditutup:** injeksi `systemMessage` hanya memastikan pack *tersedia* di konteks sebelum respons pertama; tanpa gate, model utama tetap bebas memanggil tool apa pun lebih dulu. Kepatuhan berbasis instruksi saja tidak cukup (temuan lapangan: sekitar ~50% saja) — karena itu Head-Shot **wajib punya gate kepatuhan** di `PreToolUse` yang stateful dan pintar, bukan sekadar teks imbauan dan bukan deny-but-blanket.
- **Syarat aktif (fail-open default):** gate hanya aktif bila pack terkirim dan delivery terverifikasi (`_response_contains_headshot`), `tier2.accepted`, `target_count > 0`, confidence tinggi, dan turn/prompt masih sama. `skip`, timeout, fallback, `already_injected`, pack dari delta lama, atau self-host bypass → gate **off**.
- **Klasifikasi tool (jangan "di luar target = block"):** read/search (mis. `fb_read_slices`, `fb_batch_search`, read file) kena gate; tool non-eksplorasi (komunikasi, task, git status, `fb_diagnose`, edit) **exempt**, dan edit tetap dijaga ReadTracker. Skor kecocokan memakai path/symbol/line-range target + relasi yang relevan dengan pertanyaan/pack (mis. file test pasangan yang dirujuk, enclosing symbol, evidence pack — bukan tetangga graf/path sembarangan): `HIT` (overlap langsung), `PARTIAL` (terkait relevan), `MISS` (tidak terkait).
- **State machine per turn (desain normatif):** pada dua percobaan read/search pertama yang terkena gate, `MISS #1` → warning/context tegas berisi target (bukan deny); `MISS #2` sebelum ada pembacaan `HIT`/`PARTIAL` yang sukses → **deny satu call** dengan `permissionDecisionReason` berisi target + alasan. Setelah deny, jendela enforcement habis: read/search berikutnya diizinkan untuk verifikasi/koreksi, tanpa deny tambahan pada turn yang sama. Berakhirnya jendela bukan bukti kepatuhan atau keberhasilan pack. Pembacaan `HIT`/`PARTIAL` yang sukses → **disarm sukses**; bukti yang membantah pack → **release miss**, tandai pack `miss`, gate off, catat alasan. Delta mid-task hanya mengganti target aktif bila delivery dan syarat aktif terverifikasi; delta lama tidak boleh mengaktifkan gate kembali. Delta baru tidak mereset plafon satu deny per turn.
- **Jalur koreksi pack & disarm berbasis hasil:** klasifikasi argumen `HIT`/`PARTIAL` di `PreToolUse` hanya kandidat kecocokan, bukan hit terverifikasi. **Disarm sukses dan hit terverifikasi baru dicatat setelah `PostToolUse` mengonfirmasi konten relevan benar-benar berhasil dibaca**, bukan sekadar path/symbol disebut, status tool sukses tanpa konten, atau hasil parsial yang tidak memuat target. Hasil belum konklusif tidak boleh dianggap sukses ataupun kontradiksi. Target tidak ada/symbol salah atau bukti valid yang membantah pack langsung memicu release miss, tanpa syarat membaca ≥2 file lain. Error transport/izin atau kegagalan tool umum bukan bukti pack salah; jangan dihitung sebagai pelanggaran maupun hit sukses, dan jalur verifikasi tetap terbuka tanpa memperpanjang jendela enforcement. Gate ini tidak mengubah kontrol akses/izin tool yang lain.
- **Confidence & PARTIAL berbasis bukti:** confidence tinggi adalah syarat aktivasi, bukan jaminan kebenaran. `PARTIAL` perlu alasan relasi yang dapat ditelusuri ke pertanyaan/pack (test pair yang dirujuk, enclosing symbol, evidence pack); kedekatan graf/path saja tidak cukup. Simpan alasan relasi dan bukti hasil pembacaan agar verifikasi terkait yang sah diterima tanpa menghasilkan kepatuhan semu.
- **Kepatuhan ≠ kegunaan:** laporkan first-call hit/gate compliance **terpisah** dari relevansi, kontribusi pack terhadap jawaban, kualitas hasil, dan biaya discovery tambahan. Percobaan cocok, hit terverifikasi, release miss, serta habisnya jendela enforcement harus dibedakan. Kepatuhan tinggi tidak boleh menutupi pack salah atau penurunan kualitas; bukti runtime tetap dari sesi real. Gate tidak menggantikan perbaikan refresh yang menutup bukti baru atau pemotongan konteks continuation; temuan tersebut tetap terbuka sampai perbaikannya diverifikasi tersendiri.
- **Anti-bottleneck:** jendela enforcement hanya dua percobaan read/search yang terkena gate setelah injeksi; tool exempt tidak menghabiskan jendela. Maksimal 1 deny per turn, tidak pernah mengulang deny untuk call yang sama, dan delta tidak memperpanjang jendela yang sudah habis. Monitoring hasil/kegunaan boleh berlanjut tanpa enforcement tambahan.
- **Telemetri & pengukuran:** catat `gate_warn`, `gate_deny`, `gate_release_miss`, `self_corrected`; ukur first-call hit rate, self-correction rate, dan false-block rate. Gate yang memblokir jalur verifikasi yang benar (false-block) adalah **FAIL**; kepatuhan hanya dinilai dari sesi real (`§2`, `§6`).
- **Kelayakan PASS:** selama gate kepatuhan belum ada dan belum terbukti di sesi real mendekati target §4.4/§4.5.2 (≥95% kepatuhan & kegunaan, false-block minimal), status Head-Shot tetap **HOLD**.

---

## 6. Status PASS / FAIL / HOLD

- **PASS / hijau — hanya lewat real test.** Verdict PASS hanya boleh diberikan bila ada bukti sesi Antigravity IDE real/otonom (bukti peringkat 1, bagian 4): model yang disyaratkan, prompt valid, goal + hard budget, hasil sesuai kriteria, kualitas tidak turun. Suite test deterministik, unit/integration, stub, mock, replay, offline check, atau pembacaan kode **bukan** dasar kelayakan PASS, walaupun seluruhnya lulus.
- **HOLD** — status default selama belum ada bukti real test yang valid, termasuk bila semua suite test hijau. Juga selama: cacat logika terbuka; bukti kurang (suite/stub/mock/replay/satu run); syarat model/prompt/budget tidak dipenuhi; ada klaim belum diverifikasi reviewer.
- **FAIL** — run real yang gagal pada output Head-Shot (`§4.5.1`: tidak sesuai, ngawur, tidak relevan, atau tidak membantu AI utama) maupun tidak memenuhi goal/budget/kualitas; termasuk gate kepatuhan yang false-block terhadap verifikasi/jalur yang benar (`§5.1`).
- **HOLD** tambahan selama gate kepatuhan Head-Shot (`§5.1`) belum ada/belum terbukti di sesi real atau kepatuhannya masih jauh di bawah target meskipun output pack benar.
- Reviewer menuliskan verdict + alasan berbasis bukti di `Reviewer Chat.md`; executor tidak boleh mengubah verdict reviewer. Executor/Reviewer dilarang menulis "PASS mekanis", "PASS suite", atau sinonim hijau lain yang bersumber dari suite test/stub/mock/replay.

---

## 7. Aturan Koordinasi & Integritas

- `Reviewer Chat.md` adalah media koordinasi. **Baca tail sebelum menulis**; jangan hapus entri pihak lain. Bila chat dikosongkan user, aturan permanen tetap di `Rules.md`.
- **`Head-shot Feedback.md` adalah log umpan balik lapangan Head-Shot.** Agen/Reviewer/User yang merasakan langsung perilaku Head-Shot di workspace development boleh dan dianjurkan menulis temuan, kekurangan, bug, serta saran perbaikan di `Head-shot Feedback.md` (jangan hapus entri pihak lain). **Executor WAJIB selalu membaca `Head-shot Feedback.md` sebelum memulai atau melanjutkan perbaikan maupun loop real test Head-Shot**, lalu menindaklanjuti temuan terbuka di dalamnya.
- Jangan commit/push kecuali diminta user.
- Jangan hapus fitur yang masih berlaku: Prompt Polish/`prompt_improve.py`, `tactical_briefing.py`, BYOM model selector.
- Dilarang mengakali uji: menanam target di prompt, mem-fit parameter agar lulus, mengubah rubrik setelah melihat ON, menyembunyikan run gagal, atau mengklaim "selesai" tanpa menjalankan test.
- Dilarang mengangkat lulusnya suite test (deterministik/stub/mock/replay) menjadi verdict PASS atau status hijau; suite hanya guard regresi.
- Bila sumber tidak mendukung klaim, tulis "belum terverifikasi" secara eksplisit.
