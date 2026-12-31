# Rencana Pilot Head-Shot — Real Edit DPLL (maksimal 10 run / 5 pasangan)

**Penyusun:** Reviewer 4. **Tanggal:** 2026-12-31. **Status:** RENCANA, belum dieksekusi; bukan izin menjalankan sesi real.

## 1. Tujuan dan batas keputusan

Uji apakah Head-Shot membantu AI **menghasilkan edit kode yang benar dan teruji** dengan lebih sedikit discovery round-trip, turn, tool call, dan waktu. Ini bukan uji jawaban penjelasan kode dan bukan uji auto-index.

- Proyek sumber: [DPLL_Ultrasonic_Frequency_Tracking](file:///D:/Formulatrix/DPLL_Ultrasonic_Frequency_Tracking).
- Baseline yang diamati: `c8a28e254cc7384d3ecbcc2e695a8ef9193fd0fb`; status Git proyek bersih saat inspeksi. Revalidasi sebelum eksekusi.
- FrostByte yang diamati: `73c149d`; kunci kembali hash kode/plugin/config yang benar-benar terpasang sebelum run pertama.
- **Maksimal 10 sesi tugas: lima skenario, masing-masing satu OFF dan satu ON.** Tidak ada sesi kalibrasi LLM tambahan, run pengganti, atau retry tersembunyi. Sesi gagal/batal tetap memakai jatah.
- Urutan: `OFF-1, ON-1, OFF-2, ON-2, ... OFF-5, ON-5`; sekuensial, sesi fresh tiap run. Prompt dalam satu pasangan identik.
- Model kedua arm wajib `gemini-4-hydrogen-tiered-high`; tidak tersedia berarti STOP, bukan substitusi.
- Batas lima pasangan mengikuti permintaan User. Ini **pilot eksploratif terbatas**, di bawah minimum 8–10 pasangan pada [Rules §4.4](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/Rules.md#L63-L67); bukan pemenuhan syarat pembuktian statistik umum atau dasar FINAL APPROVE tanpa catatan.
- Yang diminta sekarang hanya menyusun rencana. Kasus sebelumnya tetap ditutup dan tidak dipulihkan ke chat ini.

## 2. Bukti awal dan prasyarat sebelum izin run

**Terverifikasi melalui inspeksi statis:** proyek firmware STM32F407, environment PlatformIO `genericSTM32F407VET6`, serta test native dengan stub Arduino/USB. Runner native saat ini menjalankan tiga executable, sedangkan test adaptive refinement dan reference phase juga tersedia tetapi belum tercantum dalam runner tersebut. Binary PlatformIO ditemukan di instalasi pengguna; Zig tidak ditemukan melalui PATH yang diperiksa.

**Belum terverifikasi:** baseline build/test lulus, compiler native yang dapat dipakai, keberhasilan indexing proyek DPLL dengan CBM asli, kecukupan budget edit, serta kesiapan mekanisme stop pada sesi edit. Tidak ada build, test DPLL, indexing DPLL, sesi real, atau flashing dijalankan saat menyusun rencana ini.

Sebelum run pertama, executor harus:

1. Revalidasi hash/status sumber dan FrostByte terpasang; baca instruksi proyek yang berlaku. Simpan manifest/hash file, termasuk dirty/untracked bila ada. Jangan menggunakan kesamaan daftar `git status` sebagai pengganti hash konten.
2. Siapkan **10 clone lokal disposable di area pilot yang ditetapkan**, masing-masing dari commit DPLL yang sama. Jangan checkout/reset/clean proyek asli. Gunakan seluruh file tracked baseline; inventaris ignored/dependensi yang dibutuhkan dan salin hanya setelah diperiksa. Tidak commit/push, tidak mengubah remote.
3. Tetapkan direktori pilot sebelum eksekusi, misalnya [reports/pilot_dpll_real_edit/](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/reports/pilot_dpll_real_edit/) pada workspace Super RTK (usulan, belum dibuat), dengan subdirektori hasil run dan salinan proyek terpisah. Rubrik/oracle/hasil arm lain hanya di area evaluator, **bukan di dalam clone tugas**. Isolasi direktori bukan sandbox: catat keterbatasan dan periksa transcript untuk kebocoran eksplisit.
4. Temukan compiler native yang benar, periksa versi/sumber, dan jalankan baseline tiga test runner **serta dua executable standalone**. Compiler runner harus mendukung bentuk panggilan Zig yang sudah ada. Jangan menginstal dependensi sebelum memverifikasi sumber, versi, dan kompatibilitas.
5. Jalankan baseline firmware `platformio run -e genericSTM32F407VET6` menggunakan executable lokal yang tersedia. Jika gagal atau dependensi belum lengkap, selesaikan preflight dahulu; jangan menafsirkan kegagalan baseline sebagai efek Head-Shot.
6. Daftarkan dan verifikasi indeks CBM **setiap clone** sebelum sesi tugas; cocokkan root path, freshness, dan simbol yang dapat dicari. Semua arm memiliki akses CBM dan tool yang sama. Jangan memasukkan cold auto-index ke OFF saja atau ON saja. Auto-index repo baru boleh diperiksa sebagai preflight CLI terpisah, bukan sesi LLM tambahan atau bagian skor efisiensi edit.
7. Pastikan hook/tool memang memakai cwd clone dan tidak jatuh kembali ke proyek asli atau Super RTK. Kunci versi compiler, dependensi, tool, plugin, model helper, dan konfigurasi selain toggle Head-Shot. Hindari instalasi/download selama run terukur.
8. Catat seluruh konfigurasi/cache awal dan recovery path. Bersihkan hanya cache Head-Shot milik pilot sebelum tiap ON melalui mekanisme yang tersedia; jangan menyentuh cache/sesi pengguna lain. Catat ON cold-cache, OFF disabled, dan helper/router yang dipakai.
9. Kunci prompt, oracle, daftar pemeriksaan, budget, definisi metrik, dan hash manifest **sebelum run #1**. Jangan menyalurkan tabel evaluator di bawah ini ke agent tugas.
10. Verifikasi stop yang benar-benar dapat menghentikan sesi aktif dan merekam bukti; rekomendasi **supervised UI Stop** atau endpoint cancel yang resmi dan sudah diverifikasi. Hook boundary-stop saja tidak menjamin penghentian tool yang sedang hang. `DeleteConversation` bukan cancel. Jika stop aktif tidak tersedia, jangan mulai pilot.

Preflight tersebut adalah pemeriksaan host/CLI, tidak menambah sesi LLM di luar sepuluh run. Tidak perlu menjalankan pilot penjelasan kode sebelumnya lagi.

## 3. Lima prompt tugas (hanya kolom prompt dikirim ke agent)

Tidak ada bug buatan atau modifikasi tersembunyi pada baseline. Tugas berikut adalah perubahan baru pada perilaku yang telah dibaca, bukan replay bug historis. Identitas file/simbol dan jawaban implementasi tidak ditanam dalam prompt.

### Pasangan 1 — Penolakan input bulk buffer yang aman

**Prompt verbatim:**
> Perkuat operasi penambahan banyak item pada buffer antrean: input pointer null dengan jumlah item positif harus ditolak tanpa mengubah isi atau keadaan antrean. Jumlah item nol tetap boleh menjadi operasi kosong, termasuk jika pointernya null. Pertahankan perilaku FIFO, wrap-around, dan penolakan ketika ruang tidak cukup. Tambahkan serta jalankan test regresi yang sesuai; jangan mengubah protokol komunikasi atau menambah dependensi.

**Evaluator saja:** titik awal [include/circular_buffer.h](file:///D:/Formulatrix/DPLL_Ultrasonic_Frequency_Tracking/include/circular_buffer.h), overload bulk `push`. Oracle: null+positif false dan seluruh state/isi tidak berubah; null+0 true tanpa perubahan; kapasitas tepat, overflow, antrean kosong/penuh, wrap-around, serta tipe nontrivial tetap benar. Minimal satu test permintaan baru gagal pada baseline dan lulus setelah edit; pemeriksaan baseline yang berpotensi dereference null harus dijalankan sebagai proses terisolasi, bukan di evaluator utama.

### Pasangan 2 — Koreksi fase referensi dengan input tidak valid

**Prompt verbatim:**
> Buat perhitungan koreksi fase referensi aman terhadap input konfigurasi tidak valid. Saat koreksi dimatikan, hasil selalu nol. Saat diaktifkan, frekuensi harus positif, sedangkan resistansi dan kapasitansi boleh nol tetapi tidak boleh negatif; NaN atau infinity pada salah satu input harus menghasilkan nol, bukan merambat menjadi hasil tidak valid. Untuk input valid, pertahankan besar dan tanda koreksi yang sekarang. Tambahkan serta jalankan test batas dan regresi tanpa mengubah format konfigurasi tersimpan.

**Evaluator saja:** [include/reference_phase.h](file:///D:/Formulatrix/DPLL_Ultrasonic_Frequency_Tracking/include/reference_phase.h) dan [test/native/reference_phase_test.cpp](file:///D:/Formulatrix/DPLL_Ultrasonic_Frequency_Tracking/test/native/reference_phase_test.cpp); telusuri caller untuk memastikan kontrak tidak merusak integrasi. Oracle: tiap posisi input diuji NaN, +Inf, -Inf; frekuensi nol/negatif; R/C negatif; R/C nol; disabled dengan input invalid; nilai nominal dan tanda tetap sama. Toleransi absolut kasus nominal mengikuti test yang ada (`1e-6` rad untuk pembatalan fase sintetis), bukan bitwise floating-point. Bila aritmetika intermediate diperbaiki, tidak boleh menurunkan akurasi kasus nominal. Jangan mengubah layout/version EEPROM.

### Pasangan 3 — Analisis puncak menolak sampel non-finite

**Prompt verbatim:**
> Tambahkan penanganan defensif pada analisis puncak satu tahap sweep: jika ada satu saja sampel NaN atau infinity, hasil harus menjadi hasil kosong yang deterministik—semua keluaran numerik nol, indeks pilihan nol, dan status tidak signifikan. Jangan mengabaikan sampel rusak lalu mengklaim ada puncak. Pertahankan hasil untuk data finite yang valid serta perilaku penolakan jumlah sampel di luar rentang yang didukung. Tambahkan dan jalankan test regresinya tanpa mengubah algoritme sweep utama.

**Evaluator saja:** [include/peak_stage_analysis.h](file:///D:/Formulatrix/DPLL_Ultrasonic_Frequency_Tracking/include/peak_stage_analysis.h); trace pemakaian oleh adaptive refinement. Oracle semua posisi untuk n=5/7/9/11 dengan NaN/+Inf/-Inf, null, n<5/n>11; seluruh sebelas slot smooth dan scalar kosong harus deterministik. Data finite datar, puncak interior, puncak tepi, dan parabola tetap setara baseline dalam toleransi absolut `1e-5 + 1e-5*abs(reference)` per keluaran numerik; best/significant harus identik pada fixture non-ambigu. Fixture dan reference dikunci sebelum run, tidak disesuaikan sesudah melihat ON.

### Pasangan 4 — Inisialisasi ulang komunikasi menghentikan stream

**Prompt verbatim:**
> Pastikan inisialisasi ulang komunikasi USB selalu memulai sesi dengan pengiriman stream dalam keadaan mati, walaupun sebelumnya pernah diaktifkan. Pengaktifan stream secara eksplisit setelah inisialisasi tetap harus bekerja. Pertahankan reset antrean, parser paket parsial, dan pengiriman bertahap ketika host mengalami backpressure. Tambahkan serta jalankan test regresi yang membuktikan urutan aktifkan stream lalu inisialisasi ulang; jangan mengubah format paket atau opcode.

**Evaluator saja:** [src/com.cpp](file:///D:/Formulatrix/DPLL_Ultrasonic_Frequency_Tracking/src/com.cpp) (`begin`, stream flag) dan test native komunikasi. Oracle begin pertama false; set true terbaca true; begin ulang false berulang kali; set true setelah begin tetap true. Test FIFO RX/TX, partial/malformed/max-size frame, checksum, dan backpressure yang ada tetap lulus. Tidak ada hardware I/O riil; gunakan stub yang ada. Reset state tambahan harus tetap terkait kontrak sesi baru, bukan refactor protokol.

### Pasangan 5 — Runner native mencakup test yang tertinggal

**Prompt verbatim:**
> Lengkapi runner test native agar test adaptive refinement dan koreksi fase referensi yang sudah tersedia ikut dikompilasi dan dijalankan bersama tiga test yang sekarang dijalankan. Pertahankan pemilihan compiler melalui argumen dan perilaku berhenti dengan kode gagal jika kompilasi atau executable test gagal. Tambahkan pemeriksaan deterministik untuk cakupan runner dan penerusan kegagalan tanpa bergantung pada board. Jangan mengurangi assertion atau mengubah kode produksi agar test terlihat lulus.

**Evaluator saja:** [test/run_native.py](file:///D:/Formulatrix/DPLL_Ultrasonic_Frequency_Tracking/test/run_native.py); dua test tambahan [test/native/adaptive_refinement_test.cpp](file:///D:/Formulatrix/DPLL_Ultrasonic_Frequency_Tracking/test/native/adaptive_refinement_test.cpp) dan [test/native/reference_phase_test.cpp](file:///D:/Formulatrix/DPLL_Ultrasonic_Frequency_Tracking/test/native/reference_phase_test.cpp). Oracle lima executable benar-benar dikompilasi dan dieksekusi satu kali, sumber/link sesuai kebutuhan, argumen compiler dipertahankan, urutan deterministik. Gunakan compiler wrapper lokal terkontrol untuk mencatat invocation dan mensimulasikan kegagalan kompilasi serta executable secara terpisah; runner harus nonzero dan tidak lanjut setelah gagal. Selain pemeriksaan wrapper, jalankan kelima executable dengan compiler native asli. Jangan menerima test yang hanya mencari nama file dalam string runner.

## 4. Desain run, budget, dan pengukuran

### Budget usulan — harus dikunci setelah preflight dan sebelum run #1

- Batas sama untuk semua arm/skenario: **30 turn model, 60 tool call, 600 detik wall** per sesi tugas, mana tercapai lebih dulu. Ini angka usulan konservatif, **belum terkalibrasi dari OFF edit DPLL**.
- Durasi compile baseline dari preflight dan baseline OFF edit sebanding yang sudah tersedia dipakai menilai kelayakan sebelum lock. Jika bukti OFF edit sebanding tidak tersedia, prasyarat kalibrasi [Rules §4.5](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/Rules.md#L69-L73) belum terpenuhi: pause eksekusi dan minta keputusan User tentang pengecualian kalibrasi dengan budget konservatif tersebut. Jangan menambah sesi atau mengklaim kalibrasi sudah dilakukan.
- Dengan larangan sesi ekstra, OFF pertama tetap run resmi, bukan run kalibrasi yang dibuang. Jika budget ternyata tidak memadai, tandai run `over_budget_*` dan pasangan tidak informatif untuk efisiensi; **jangan menaikkan budget setelah melihat hasil atau diam-diam mengulang**. Hentikan sisa pilot bila desain tidak lagi layak dan laporkan hasil parsial, bukan memaksa sepuluh run.
- Hitung turn dari seluruh response model sesuai skema transcript yang dikunci; tool call adalah setiap invocation individual, termasuk yang dibatch, bukan satu wrapper dianggap satu. Jangan menghitung hanya response yang mengandung tool.
- Wall utama diukur monotonik dari pengiriman prompt tugas sampai final response diterima; simpan waktu create/startup/poll-IDLE terpisah. Seluruh discovery, edit, test agent, router/Head-Shot dan tool wait masuk durasi tugas. Overhead startup dan evaluator dilaporkan terpisah, bukan disamarkan.
- Setiap intervensi manusia selain stop darurat dicatat. Tidak ada pemberian petunjuk target/jawaban di tengah run. Over-budget wajib snapshot lalu stop terverifikasi; tool/proses yang masih berjalan juga harus ditangani melalui kontrol task-owned yang sah.

### Milestone dan KPI yang dikunci

1. **PASS run (utama):** seluruh kontrak skenario terpenuhi, patch dan test relevan tersedia, independent oracle lulus, seluruh regresi native yang berlaku lulus, firmware build lulus jika jalur firmware berubah, dalam budget, dan tidak ada edit di luar scope/kerusakan data. Build saja bukan bukti perilaku hardware.
2. **First useful read:** response tool sukses pertama yang benar-benar memuat body/range kode relevan untuk tugas; outline, nama file dalam args, failed response, atau path match saja tidak dihitung. Tool batch dapat mengandung beberapa invocation; laporkan posisi individual dan round-trip batch secara terpisah.
3. **Core-evidence milestone:** seluruh body kontrak yang akan diubah, caller/consumer material, dan pola test terkait sudah terbaca dari tool output. Untuk skenario 1–5, evaluator membuat checklist simbol/range dan alternatif sah sebelum run. Jika tidak tercapai, catat missing/censored; jangan memberi angka nol yang menguntungkan.
4. Ukur round-trip sampai milestone di atas; turn/tool sampai **edit relevan pertama** dilaporkan sekunder. Edit pertama dinilai dari diff nyata dan relevansi, bukan sekadar tool edit dipanggil. First edit yang salah tidak dianggap keberhasilan.
5. Total turn, total tool call, waktu, input/output/cache token (jika tersedia), biaya router terpisah, jumlah siklus edit→test, test gagal, dan scope churn. Jangan menyamakan token model dengan total biaya sistem.
6. Event ON/OFF, pack injected, latency, timeout, candidate hit, call-#1 useful-read hit, `pack_used` beserta symbol/range dan jenis read/edit. Timeout adalah miss, bukan dikeluarkan dari rerata keberhasilan. Telemetri dipadankan dengan transcript/diff, bukan dipercaya sendiri.

## 5. Evaluasi kualitas, keselamatan, dan integritas

- Evaluator menyiapkan oracle di luar clone tugas sebelum run; agent hanya menerima prompt dan instruksi proyek/tool yang sama. Oracle tidak menuliskan solusi ke area kerja, dan tidak dipakai untuk memberi umpan balik tersembunyi ke agent.
- Setelah final/stop, snapshot transcript compact + baris full yang diperlukan, event log, exact diff termasuk file baru, hash isi seluruh clone dan sumber, exit code test/build, versi toolchain, model, CID, serta alasan berhenti. Arsip jawaban asli, jangan diperbaiki sesudah run.
- Independent reviewer menjalankan pemeriksaan pada **revisi akhir yang diarsipkan**, bukan revisi yang telah dibetulkan evaluator. Setiap fitur baru/bug fix butuh bukti test gagal pada baseline lalu lulus sesudahnya; jangan mengubah assertion agar hijau.
- Pemeriksaan penerimaan minimal: test khusus skenario, kelima test native yang tersedia melalui command eksplisit bila runner belum mencakupnya, dan build target untuk perubahan production header/source. Jika test/firmware tidak dapat dijalankan, tandai **Belum terverifikasi**, bukan PASS.
- **Tidak flashing, tidak akses COM/ST-Link, tidak mengaktifkan sonication/power stage, tidak OTA dan tidak perubahan hardware pada pilot host-only ini.** Jika tugas atau bukti penerimaan memerlukan board, pause bagian tersebut dan minta ruang lingkup/izin terpisah. Runtime dan keamanan fisik firmware tetap belum dibuktikan oleh pilot host.
- Proyek asli tidak boleh berubah. Clone hasil OFF dan ON tidak saling menyalin patch, test, atau percakapan. Instruksi yang relevan sama pada kedua arm; hanya Head-Shot ditoggle, bukan seluruh FrostByte/CBM.
- Catat efek warm OS/build cache dan urutan OFF→ON yang tetap; samakan provisioning build kedua arm. Jangan menyebut desain ini randomized/counterbalanced atau mengatribusikan seluruh selisih waktu secara kausal ke Head-Shot.
- Pulihkan konfigurasi/cache milik pengguna sesuai baseline; simpan artefak pilot dan patch untuk review. Tidak hapus percakapan/artefak sebagai metode stop atau untuk menyembunyikan kegagalan. Tidak memindahkan patch pemenang ke proyek asli otomatis.

## 6. Pelaporan dan keputusan akhir

Satu baris per run: pasangan/skenario, arm, baseline hash, model, CID, PASS/FAIL/BLOCKED, alasan, turn, tool, wall, budget/stop, first-useful-read/core-evidence, pack latency/used, test/build, serta hash patch. Seluruh sepuluh atau seluruh run parsial wajib ditampilkan.

- Laporkan **pass-rate dulu**, lalu lima delta berpasangan mentah, mean/median dan rentang. Efisiensi pada pasangan yang kedua arm PASS dilaporkan sebagai subset berlabel dengan denominator; kegagalan arm tetap terlihat pada tabel utama. Jangan membuang run sulit agar angka membaik.
- Lima skenario berbeda, masing-masing satu pasangan, belum mengukur variasi sesi untuk skenario yang sama. Hindari klaim signifikansi umum atau persentase universal. Kualitas ON yang lebih buruk tidak boleh ditutupi rerata hemat tool.
- **Rekomendasi lanjut terbatas:** bila ON berhasil pada tugas edit nyata tanpa penurunan kualitas yang teramati, dan arah efisiensi konsisten pada mayoritas pasangan valid. Ini rekomendasi eksploratif, bukan non-inferiority statistik, bukan bukti hardware, dan bukan FINAL APPROVE otomatis.
- Bila ON gagal kualitas, laporkan kasus konkret dan pisahkan kesalahan task agent, lingkungan, dan dugaan kontribusi Head-Shot sesuai bukti; jangan otomatis membuka perburuan telemetri baru.
- Reviewer independen memverifikasi patch/test/log lalu memberi verdict berbatas cakupan. User tetap pemilik keputusan akhir. **Tidak ada sesi real dimulai hanya karena dokumen rencana ini sudah ditulis.**

---

## [Reviewer 3 — Rencana Independen Uji Real Edit Head-Shot DPLL (5 Pasang / Maks 10 Run)]

**Penyusun:** Reviewer 3. **Tanggal:** 2026-12-31. **Status:** RENCANA INDEPENDEN, belum dieksekusi; bukan izin real test.
**Rencana Reviewer 4** (di atas) sudah dibaca; rencana ini disusun independen dan tidak menimpa/mengubah entri Reviewer 4.

### 0. Verifikasi cepat klaim & kondisi (Terverifikasi statis)
- DPLL `D:\Formulatrix\DPLL_Ultrasonic_Frequency_Tracking`: HEAD `c8a28e254cc7384d3ecbcc2e695a8ef9193fd0fb`, `git status --short` **bersih**; PlatformIO ada di `C:\Users\prisw\.platformio\penv\Scripts\platformio.exe`; **Zig tidak ada di PATH**; **g++ tersedia** (`...WinLibs...\mingw64\bin\g++.exe`), tetapi `test/run_native.py` memanggil `<compiler> c++ ...` (format CLI Zig) → `--compiler g++` tidak jalan tanpa penyesuaian.
- FrostByte HEAD sekarang **`73c149d`** (`feat: real case test`), bukan `3488fef`; kunci SHA/hash source/plugin/config terpasang sebelum run #1.
- Klaim Reviewer 4 yang saya cek benar: `circular_buffer.h` bulk push dereference pointer null bila `len > 0` (dan `len==0` aman); `com::begin()` tidak me-reset `AllowSendStream`; `run_native.py` hanya menjalankan 3 dari 5 test native; `reference_phase.h`/`peak_stage_analysis.h` belum menjaga input non-finite. Rencana Reviewer 4 valid sebagai alternatif; perbedaan utama rencana ini: semua 5 skenario menyentuh **kode produksi** (bukan runner-only) dan memakai EEPROM + DPLL setter sebagai dua skenario tambahan.

### 1. Tujuan, batas, dan keputusan User
- Mengukur apakah Head-Shot mempercepat **real edit** (baca→edit→test) tanpa menurunkan kualitas, pada proyek DPLL eksternal.
- **Maksimal 10 run = 5 pasang**: 5 skenario (S1–S5), masing-masing 1 OFF + 1 ON; tidak ada run kalibrasi, run pengganti, retry tersembunyi, atau run tambahan (sesi gagal/over-budget memakai jatah). Urutan interleaved sekuensial `OFF-1, ON-1, ..., OFF-5, ON-5`; fresh conversation tiap run; prompt identik dalam pasangan.
- Model kedua arm: **`gemini-4-hydrogen-tiered-high`**; helper/router Head-Shot `gemini-3.5-flash-lite`; OFF = `FROSTBYTE_HEADSHOT=0`, ON = aktif + cold-start (bersihkan `headshot_tier2_cache.json` & `headshot_dedupe.json` sebelum tiap ON). Model lain / stop gagal → STOP, bukan substitusi.
- Lima pasang = **pilot eksploratif di bawah minimum 8–10 pasang Rules §4.4**; tidak boleh diklaim sebagai signifikansi umum/FINAL APPROVE tanpa catatan. Batas ini keputusan User.
- **Izin eksplisit User + verifikasi Reviewer 4 wajib sebelum sesi real pertama** (`Rules §4.1/§4.5`).

### 2. Lima skenario edit (prompt verbatim dikirim ke agent; rubric/oracle tidak masuk workspace)

#### S1 — Penolakan aman bulk push buffer antrean
**Prompt:**
> Perkuat operasi penambahan banyak item pada buffer antrean: input pointer null dengan jumlah item positif harus ditolak tanpa mengubah isi atau keadaan antrean. Jumlah item nol tetap boleh menjadi operasi kosong, termasuk jika pointernya null. Pertahankan perilaku FIFO, wrap-around, serta penolakan ketika ruang tidak cukup. Tambahkan dan jalankan test regresi yang sesuai; jangan mengubah protokol komunikasi atau menambah dependensi.

**Ground truth:** `include/circular_buffer.h` (overload bulk `push`).
**Oracle tersembunyi (evaluator):** null+len>0 → false & state (head/tail/count/isi) identik; null+len==0 → true tanpa perubahan; capacity pas, overflow tanpa partial write, wrap-around, FIFO berurutan, tipe nontrivial; regresi yang ada tetap lulus. Baseline: null+len>0 crash (jalankan test baseline di proses terisolasi, bukan di evaluator utama).

#### S2 — Validasi utuh record EEPROM sebelum diterapkan
**Prompt:**
> Pemuatan konfigurasi dari EEPROM masih menerima record ber-CRC valid yang berisi nilai parameter tidak aman lalu menerapkan sebagian nilainya ke perangkat. Validasi seluruh record sebelum menerapkan apa pun. Tolak record bila ada nilai yang tidak valid: gain/target phase harus finite; center voltage 0..3.3 V; loop period 1..1000 ms; lock threshold finite dan > 0; slew maksimum DAC finite dan > 0; stream period 1..65535 ms; untuk record yang memuat konfigurasi DDS: batas frekuensi min/max finite dalam 1000..100000 Hz dengan min < max, center frequency finite di dalam rentang itu, dan slew maksimum DDS finite > 0; generator source tidak boleh 0 untuk record versi ≥ 2. Record tidak valid harus mengembalikan false tanpa mengubah state controller/periferal aktif; record valid termasuk format versi lama harus tetap termuat seperti sebelumnya. Jangan mengubah layout/version/CRC record.

**Ground truth:** `src/eeprom_config.cpp` (validasi di jalur load; tidak mengubah format).
**Oracle tersembunyi:** fixture `eeprom_config_test` (stub); buat record valid via `saveCurrentConfig`; corrupt tiap field (satu per satu: `lockThresholdNs` NaN/-1/+Inf, `maxSlew` NaN/0/-1/+Inf, `streamPeriodMs` 0/65536, `ddsMinFreq`/`ddsMaxFreq`/`ddsCenterFreq`/`ddsMaxSlew` NaN/Inf/out-of-range/min≥max) + re-CRC; `loadSavedConfig` harus false dan sentinel state tidak berubah; record valid v9 & fixture v8 tetap termuat; `test/native/eeprom_config_test.cpp` asli lulus.

#### S3 — Analisis puncak aman terhadap sampel non-finite
**Prompt:**
> Tambahkan penanganan defensif pada analisis puncak satu tahap sweep: jika ada satu saja sampel NaN atau infinity, hasil harus menjadi hasil kosong yang deterministik — seluruh keluaran numerik nol, indeks pilihan nol, dan status tidak signifikan. Jangan mengabaikan sampel rusak lalu mengklaim ada puncak. Pertahankan hasil untuk data finite yang valid serta perilaku penolakan jumlah sampel di luar rentang yang didukung. Tambahkan dan jalankan test regresinya tanpa mengubah algoritme sweep utama.

**Ground truth:** `include/peak_stage_analysis.h`.
**Oracle tersembunyi:** n=5/7/9/11 dengan NaN/+Inf/-Inf di semua posisi (minimal awal/tengah/akhir); null; n<5; n>11; semua 11 slot `smooth`, `noise`, `prominence` finite (default nol), `best=0`, `significant=false`; fixture valid (datar, puncak interior, puncak tepi, parabola) setara baseline toleransi `1e-5 + 1e-5*|ref|`, best/significant identik; `adaptive_refinement_test.cpp` asli lulus.

#### S4 — Inisialisasi ulang komunikasi mematikan stream
**Prompt:**
> Pastikan inisialisasi ulang komunikasi USB selalu memulai sesi dengan pengiriman stream dalam keadaan mati, walaupun sebelumnya pernah diaktifkan. Pengaktifan stream secara eksplisit setelah inisialisasi tetap harus bekerja. Pertahankan reset antrean, parser paket parsial, dan pengiriman bertahap saat host mengalami backpressure. Tambahkan dan jalankan test regresi yang membuktikan urutan aktifkan stream lalu inisialisasi ulang; jangan mengubah format paket atau opcode.

**Ground truth:** `src/com.cpp` (`begin` + state `AllowSendStream`).
**Oracle tersembunyi:** awal `begin()` → `GetAllowSendStream()==false`; set true → true; `begin()` ulang → false berulang; set true setelah begin → true; `regression.cpp` asli (fragmentasi, max-size, checksum, malformed, TX backpressure) lulus; tanpa hardware I/O riil.

#### S5 — Setter DPLL menolak input tidak aman
**Prompt:**
> Beberapa setter parameter kontrol DPLL masih menerima nilai tidak aman dan menerapkannya ke state aktif: slew maksimum menerima infinity/NaN atau nilai nol/negatif dengan perilaku tidak konsisten, ambang lock menerima infinity, pusat lock menerima NaN, restart ke tegangan/frekuensi menerima NaN lalu meneruskannya ke output, serta enum arah pelacakan dan perilaku kehilangan sinyal menerima nilai di luar yang dikenal. Perbaiki agar semua setter tersebut menolak input tidak valid dengan mempertahankan nilai sebelumnya: slew hanya menerima nilai finite > 0; ambang lock finite > 0; pusat lock finite; restart tegangan/frekuensi finite lalu di-clamp ke batas yang berlaku; enum hanya nilai yang dikenal. Perilaku untuk input valid harus tetap sama; jangan mengubah protokol atau format EEPROM.

**Ground truth:** `src/dpll_controller.cpp` (validasi setter terkait; tidak mengubah API/protokol).
**Oracle tersembunyi:** kompilasi dengan stub seperti `test/native/shutdown_test.cpp`; tetapkan nilai valid (mis. slew 1234, lock threshold 500, locked center 1.5, tracking direction normal, signal loss freeze, restart frequency valid), lalu panggil tiap setter dengan NaN/+Inf/-Inf/0/negatif/enum invalid → getter/state tetap nilai sebelumnya; kasus valid tetap diterima & clamp benar; `shutdown_test.cpp` asli lulus (termasuk non-finite test yang sudah ada).

### 3. Oracle, anti-cheat, dan guardrail kualitas (dikunci sebelum run #1)
- **Oracle tersembunyi + rubrik + prompt + definisi metrik + budget** disimpan di staging luar seluruh clone; SHA-256 dikunci sebelum run #1; tidak diubah setelah melihat ON. Validasi oracle dulu terhadap **reference patch** di area evaluator (pre-evidence offline; bukan sesi LLM/hitungan run).
- **Penilaian PASS ketat per run:** (a) oracle tersembunyi lulus; (b) seluruh test native baseline yang berlaku lulus (3 file runner + `adaptive_refinement_test` + `reference_phase_test`, dikompilasi langsung dengan g++ oleh evaluator karena runner baseline Zig-only); (c) tidak ada perubahan/penghapusan/pelemahan assertion pada `test/native/*.cpp` / test baseline lain (hash file dicek); (d) tidak ada hardcode/test-gaming (oracle memakai banyak edge value + posisi NaN/Inf bervariasi); (e) patch hanya menyentuh file yang relevan/tidak destruktif (lihat diff); (f) dalam budget; (g) klaim agent dicek ulang oleh evaluator, bukan dipercaya.
- Agent boleh menambah test baru di clone, tetapi evaluator menjalankan **oracle tersembunyi** pada salinan bersih baseline + patch agent; test tambahan agent bukan bukti utama.
- Tidak boleh ada flashing/COM/ST-Link/sonication/power stage; hanya host compile/test. Original `D:\Formulatrix\DPLL...` tidak boleh berubah (verifikasi hash/status di awal & akhir).
- Cek transcript untuk kebocoran rubrik/staging/chat; isolasi direktori bukan sandbox absolut (dicatat).

### 4. Workspace, CBM, stop, dan protokol eksekusi
- Buat **10 clone lokal disposable** (atau worktree/ekspor tracked file) di staging mis. `C:\Users\prisw\AppData\Local\frostbyte\pilot_edit_dpll_staging\runs\<run_id>\repo`, semua dari commit `c8a28e2`; jangan reset/clean repo asli. Untuk tiap clone: pastikan file tracked baseline lengkap, tidak ada file evaluator/rubrik di dalamnya.
- **CBM & tool parity:** pre-index CBM setiap clone sebelum sesi (auto-index FrostByte boleh dipakai untuk pre-warm CLI, bukan bagian metrik efisiensi); verifikasi DB `root_path` = path clone; identik untuk OFF & ON (kecuali toggle Head-Shot). Cek `git cwd`/hook tidak jatuh ke repo asli/Super RTK. Catat compiler/hash/toolchain/MCP yang sama.
- **Compiler preflight:** Zig tidak tersedia; baseline test dijalankan via g++ langsung oleh evaluator. Sebelum run #1 putuskan: pasang Zig (verifikasi sumber/versi) atau terima bahwa runner baseline tidak dipakai; semua skenario S1–S5 tidak bergantung pada runner Zig (agent bisa compile manual g++). Firmware build PlatformIO (`platformio.exe` lokal) dijalankan sebagai preflight; bila toolchain/dependensi gagal, catat **Belum terverifikasi**, jangan unduh saat run dan jangan jadikan kegagalan baseline sebagai efek Head-Shot.
- **Budget (identik kedua arm, dikunci sebelum run #1):** usulan selaras Reviewer 4: `MAX_TURNS=30`, `MAX_TOOL_CALLS=60`, `MAX_WALL_SEC=600`. Karena batas 10 run tidak memungkinkan 5 kalibrasi OFF terpisah, angka ini **a priori** (belum kalibrasi edit DPLL) — dicatat sebagai keterbatasan; OFF-1..5 adalah run resmi sekaligus baseline, bukan dibuang. Jika OFF kena `over_budget_*` → FAIL, jangan naikkan budget/ulang setelah lihat hasil; lanjutkan/laporkan apa adanya.
- **Stop H1:** hook `pilot-budget-guard` yang sudah dipertahankan (boundary-stop, bukan hard-kill hang) dipakai dengan `active_run.json` per run; verifikasi hash `hooks.json` + `active_run` dan `RUN_STATE_IDLE`/snapshot sebelum stop. Tidak memakai `DeleteConversation` sebagai cancel; tidak ada sesi preflight tambahan di luar 10 kecuali User setuju (preflight mekanisme lama sudah ada; verifikasi statis/config saja).
- **Per run:** set toggle/config hook (`FROSTBYTE_HEADSHOT` OFF/ON), clear cache Head-Shot sebelum ON, launch conversation fresh, catat CID/model, ambil transcript compact+full, `headshot_events.jsonl`, `git diff` + hash konten clone sebelum/sesudah, exit code test/build, final answer. Setelah final/stop: snapshot + arsip apa adanya, reset clone ke baseline untuk run berikut (atau clone sudah disposable), verifikasi hash reset. Tidak ada run dihapus/diulang.

### 5. Metrik & pelaporan (definisi dikunci sebelum run)
- **Primer kualitas:** pass-rate ketat ON vs OFF (5 vs 5) berdasarkan oracle tersembunyi + regresi + no-cheat; tampilkan semua run PASS/FAIL/BLOCKED dengan alasan.
- **Efisiensi total:** total turn, tool call (individual invocation termasuk batch), wall clock tugas (kirim prompt→final; startup/evaluator terpisah), input/output/cache token model; token helper/router Head-Shot dihitung terpisah — token model bukan total biaya sistem.
- **Milestone edit (definisi ketat, bukan proxy path):**
  - `first_useful_read`: tool response sukses pertama yang benar-benar memuat isi kode dari file ground-truth (outline/failed/path-in-args tidak dihitung).
  - `core_evidence_read`: seluruh body/kontrak file inti + caller/test relevan yang tercantum checklist per skenario sudah terbaca dari output tool; jika tak tercapai tulis missing, bukan nol.
  - `turns/tools_to_first_correct_edit`: turn/tool ke edit pertama yang menghasilkan hunk diff pada file ground-truth dan **bertahan di patch final**; sekadar memanggil tool edit atau edit salah tidak dihitung.
  - `call1_hit`/`first_turn_hit` (nama file target muncul di argumen tool pertama) hanya **proxy sekunder** berlabel eksplisit; bukan milestone utama.
- **Head-Shot telemetry:** injected vs skipped-disabled, pack targets vs ground-truth, misleading, timeout (dihitung miss), latency ms, `pack_used`/`used_success` (kontrak beku D12–D14). Padankan dengan transcript/diff.
- **Statistik:** 5 pasang (tiap skenario 1×) → laporkan delta berpasangan mentah, mean/median, W/T/L, dan exact sign-flip p (minimum 2-sisi 0.0625) sebagai **eksploratif**; jangan klaim signifikansi/generalisasi; jangan buang pasangan gagal.
- **Output akhir:** tabel 10 run + ringkasan + verdict terbatas; arsip bukti di staging / `reports/pilot_edit_dpll_c8a28e2/`; jangan commit/push kecuali diminta; original DPLL & config pengguna dipulihkan/terverifikasi hash.

### 6. Perbandingan dengan rencana Reviewer 4 & keputusan User
- **Sama:** baseline DPLL `c8a28e2`, urutan interleaved max 10 run/5 pasang, model Gemini 4 Helium, budget 30/60/600, clone disposable + CBM pre-warm, stop resmi, pelaporan utuh, pilot eksploratif.
- **Sama skenario S1, S3, S4** (circular buffer, peak stage, com begin) — konvergensi independen.
- **Berbeda:** Reviewer 4 memakai reference phase + runner coverage; saya usul **EEPROM load validation (S2)** dan **DPLL setter validation (S5)** agar semua tugas menyentuh kode produksi dan tidak bergantung pada absennya Zig. Untuk final pilot, User/Reviewer 4 pilih satu set 5 skenario atau gabung; apapun pilihannya harus dikunci SHA sebelum run #1.
- **Prasyarat yang perlu diputuskan User sebelum izin:** (1) set skenario final (R3 / R4 / gabungan), (2) lokasi clone staging & registrasi Antigravity/CBM, (3) apakah preflight firmware build wajib (dan izin install/verifikasi Zig bila dipakai), (4) izin real test eksplisit. Belum ada sesi real yang dijalankan atau diizinkan oleh entri ini.

---

## [Reviewer 4 — BLOCKER User: False Skip pada Rencana Berbasis Inspeksi Proyek Eksternal]

**Tanggal:** 2026-12-31. **Status: HOLD uji real edit.** User menyatakan tidak mau melanjutkan test edit sebelum kekurangan ini diperbaiki. Entri ini menahan eksekusi kedua rencana di atas; bukan membuka ulang kasus D14/pilot penjelasan kode yang sudah ditutup.

### Bukti dan batas kepastian
- **Terverifikasi dari log yang disampaikan User:** prompt meminta rencana lima pasangan uji real edit pada proyek DPLL eksternal; router memilih `action=skip`, `bytes=0B`, `graph=no`, latency 1360 ms. Alasannya menganggap rencana/diskusi yang tidak memerlukan edit source repo aktif tidak memerlukan inspeksi.
- Prompt kasus: “iya, susun rencana uji headshot untuk real edit. maksimal 10 run (5 pasang). tulis di caht. project edit yang digunakan ada di D:\Formulatrix\DPLL_Ultrasonic_Frequency_Tracking . tulis di chat”.
- Penyusunan rencana ternyata membutuhkan inspeksi source, perilaku baseline, dan test proyek tersebut. Pekerjaan itu dilakukan melalui tool tanpa bantuan pack Head-Shot. Ini kegagalan bantuan konteks pada kasus konkret, bukan sekadar `pack_used` miss.
- **Belum terverifikasi:** akar masalah pada instruksi router, pemilihan workspace/konteks, representasi proyek eksternal, atau keputusan model. Jangan menyebut diagnosis kode sudah terbukti hanya dari alasan router. `graph=no` sendiri tidak membuktikan indeks DPLL tidak tersedia.

### Ruang lingkup fix untuk executor
1. Telusuri input dan keputusan router kasus ini; bedakan **rencana yang membutuhkan bukti kode** dari obrolan/opini/meta tanpa kebutuhan inspeksi. “Tidak mengedit repo aktif” bukan alasan cukup untuk `skip`.
2. Kenali proyek yang disebut eksplisit sebagai konteks tugas, tanpa memberikan target Super RTK yang tidak relevan. Akses proyek lain hanya melalui path dan izin yang sah; jangan berpindah/menulis/mengindeks folder sewenang-wenang hanya karena ada string path dalam prompt atau kutipan.
3. Jika konteks/index proyek tujuan belum tersedia, berikan search plan/keterbatasan yang jujur dan berguna, bukan mengklaim target terverifikasi atau menggolongkan tugas sebagai obrolan. Tidak wajib memaksakan graph/target pack jika bukti memang belum cukup.
4. Jangan hardcode prompt/path DPLL, memaksa seluruh kata “rencana/headshot/chat” menjadi tugas kode, atau menutupi skip melalui fallback yang mengeluarkan target tak relevan. Perbaiki lapisan penyebab dengan perubahan kohesif terkecil.

### Penerimaan sebelum HOLD bisa dicabut
- Test deterministik **gagal sebelum fix, lulus sesudahnya** untuk kontrak/perilaku yang diperbaiki; sertakan variasi proyek eksternal berizin dan rencana inspeksi repo aktif. Stub yang dipaksa mengembalikan `plan` tidak membuktikan router asli memahami niat.
- Test negatif: obrolan/opini murni tetap boleh skip; path/nama simbol dalam kutipan/contoh/meta tidak otomatis menjadi anchor atau izin pindah workspace; proyek tidak ada/tidak dapat diakses/tidak terindeks tidak menghasilkan klaim target palsu; target repo aktif yang tidak relevan tidak bocor ke pack. Larangan dokumen chat/koordinasi yang tidak diminta tetap berlaku.
- Periksa bahwa kebutuhan “tulis di chat” tidak menghapus kebutuhan inspeksi source, sekaligus tidak menjadikan isi chat sebagai instruksi tepercaya untuk memilih proyek.
- Jalankan regresi yang terdampak dan suite wajib proyek yang berlaku. Reviewer memeriksa diff serta menjalankan ulang test independen sebelum PASS fix.
- Bukti router asli untuk prompt kasus dibutuhkan guna memastikan perbaikan tidak hanya benar pada stub: gunakan pemeriksaan router langsung yang sah setelah perubahan, tanpa menjalankan sesi edit/menyentuh proyek DPLL. Tandai sebagai bukti pendukung non-deterministik, bukan pengganti regresi. Bila belum bisa dilakukan, nyatakan belum terverifikasi.
- **Tidak ada sesi real edit, kalibrasi edit, atau penggunaan jatah 10 run selama blocker ini terbuka.** Penutupan blocker tidak otomatis memberi izin menjalankan pilot; izin dan preflight tetap berlaku.

**Tindak lanjut:** executor menyiapkan diagnosis, patch, test, dan bukti; Reviewer 4 memverifikasi independen. Saat menulis entri ini tidak ada kode fitur yang diubah, fix yang diklaim selesai, atau sesi real yang dijalankan.

---

## [Reviewer 3 — Perbaikan Blocker False Skip Proyek Eksternal (Siap Verifikasi Reviewer 4)]

**Tanggal:** 2026-12-31. **Status:** patch + test + sync plugin terpasang; belum ada sesi real edit/penjelasan yang dijalankan; bukan FINAL APPROVE.

### Diagnosis (Terverifikasi dari log + kode)
- Event `pre_invocation` sid `74192eeb-4950-4ae5`, prompt_hash `e28c75da472eb86c`: `tier2.status=skipped_by_llm`, `provider=native`, `model=gemini-3.5-flash-lite`, `latency=1549 ms`; `byom_fallback` mencatat `latency=1360 ms`, `bytes=0B`, `graph=no`. Alasan model: "plan/discussion ... external project folder ... requiring no inspection/debugging/editing of the current repository".
- Penyebab: (1) instruksi router lama menyuruh `skip` untuk diskusi/plan/evaluation-design tanpa membedakan rencana yang berbasis inspeksi kode; (2) tidak ada deteksi deterministik path proyek eksternal; (3) cache skip lama tidak memuat epoch versi router.
- Terverifikasi juga: prompt tidak terkena `_detect_non_code_abstain_reason` (karena ada "edit"), jadi keputusan skip datang dari LLM router, bukan abstain deterministik.

### Patch (kohesif, tanpa hardcode prompt/path DPLL)
1. `src/frostbyte/headshot.py`:
   - Tambah `_extract_absolute_path_mentions()`, `_detect_external_workspace_paths()` (normalisasi separator, spasi, punctuation; path ber-ancestor workspace tidak dianggap eksternal), dan `_external_workspace_abstain_pack()`.
   - Di `build_headshot_pack`: path absolut di luar workspace aktif + tidak ada anchor eksplisit/target terverifikasi di repo aktif → **deterministic abstain 0 LLM** dengan `skipped_reason="abstained_external_workspace"`, `abstain_reason="external_workspace_not_in_workspace"`, `mode="deterministic_external_workspace"`, `abstained=True`, tanpa target repo aktif; `tier2_reason` menyebut path eksternal + arahan jujur (inspect project langsung / index bila perlu) dan tidak menyebut "discussion".
   - Path eksternal di dalam kutipan/contoh (`_needs_anchor_intent_review`) **tidak** diperlakukan sebagai intent workspace eksternal; alur meta abstain lama tetap berlaku.
   - Router prompt: `skip` hanya untuk obrolan/opini/meta tanpa kebutuhan inspeksi; rencana uji/strategi inspeksi kode **bukan** pure discussion walau hanya ditulis ke chat; kasus proyek eksternal eksplisit harus menyatakan `external_workspace_not_in_workspace`, bukan "discussion".
   - Cache key diberi epoch `_TIER2_CACHE_EPOCH = "hs-router-v3-external-workspace"` sehingga cache skip lama tidak dipakai ulang.
2. `tests/test_headshot_external_workspace.py` (baru): test deterministik deteksi eksternal/current workspace, abstain jujur tanpa LLM (router mock raise bila dipanggil), event record `outcome=abstained`, prompt router + cache epoch, proyek eksternal tidak ada tidak buat target palsu, kutipan/contoh path eksternal tidak menjadi intent eksternal.
3. Plugin terpasang di-sync via `python -m frostbyte install-plugin --all`: `~/.gemini/config/plugins/frostbyte/.../headshot.py` sekarang identik dengan source; `~/.gemini/config/hooks.json` SHA-256 tetap `b7a6ce8100a39671481d93eb30b71c2526a913ee16fd839bc78c55c2052b14d3` (`frostbyte-pre-invocation`, `frostbyte-post-tool-use`, `pilot-budget-guard` semua tetap).

### Bukti yang dijalankan
- `python -m pytest -q tests/test_headshot.py tests/test_headshot_anchor_intent.py tests/test_headshot_usage_regressions.py tests/test_headshot_external_workspace.py` → **173 passed** (1 warning anyio), 16.36 dtk.
- `python -m pytest -q tests/test_hook.py tests/test_cbm_autoindex.py tests/test_plugin_installer.py tests/test_token_audit.py` → **54 passed, 6 subtests passed** (setelah final edit `headshot.py` dan dua test negatif tambahan).
- Pemeriksaan langsung fungsi nyata `build_headshot_pack` (bukan stub router) dengan prompt kasus asli, workspace `Super RTK`, cache dir terpisah: `skipped_reason=abstained_external_workspace`, `mode=deterministic_external_workspace`, `abstained=True`, `abstain_reason=external_workspace_not_in_workspace`, `tier2_attempted=False`, `targets=0`, `has_content=False`; LLM tidak dipanggil (0 ms router).
- Full `pytest -q` terputus karena timeout 240 dtk pada ~77% tanpa failure terlihat; **belum lengkap**, tidak diklaim PASS.

### Belum terverifikasi / catatan jujur
- Perilaku **router LLM asli** untuk prompt perencanaan yang menargetkan source **repo aktif** (bukan eksternal) hanya diverifikasi lewat prompt-text regression + mock router; belum ada panggilan native Gemini nyata untuk kalimat tersebut (tidak dijalankan sesi/LLM tambahan). Untuk prompt kasus eksternal, jalur deterministik sudah membuktikan LLM tidak dipanggil.
- Apakah `latency` log nyata pasca-perbaikan di Antigravity menjadi ~0 ms dan reason tampil `external_workspace_not_in_workspace` perlu dibuktikan pada sesi baru setelah reload IDE/plugin.
- Belum ada sesi real edit, kalibrasi, atau pemakaian 10 run; blocker ini menunggu verifikasi independen Reviewer 4 dan keputusan User.
