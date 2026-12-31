# Rules — Proyek FrostByte / Super RTK

Dokumen ini adalah aturan main yang mengikat **Executor (Implementer)**, **Reviewer**, dan **User** dalam pengembangan, pengujian, dan persetujuan fitur (khususnya Head-Shot dan fitur terkait). Bila terjadi konflik antar dokumen, aturan di sini yang berlaku.

---

## 1. Peran

- **User** — pemilik keputusan akhir: menentukan prioritas, mengizinkan sesi real, dan memberi FINAL APPROVE.
- **Executor (Implementer, mis. Neon)** — menulis kode, menjalankan verifikasi, menulis laporan jujur di `Reviewer Chat.md`. Tidak boleh menyetujui pekerjaannya sendiri.
- **Reviewer** — memverifikasi klaim secara langsung (baca kode, jalankan test, periksa transcript/snapshot/log), menulis verdict `HOLD` / `PASS`, dan boleh melarang test real. Reviewer tidak menulis kode fitur kecuali diminta.

Prinsip: **klaim tanpa bukti = belum terjadi.** Laporan executor adalah hipotesis sampai diverifikasi reviewer.

---

## 2. Hierarki Bukti

Urutan kekuatan bukti dari terkuat ke terlemah:

1. **Sesi Antigravity IDE real/otonom** pada repo nyata (transcript + event log + snapshot).
2. **Test deterministik** (unit/integration) yang dijalankan reviewer sendiri.
3. **Offline check / replay / CLI sintetis** — hanya bukti pendukung (pre-evidence).
4. **Mock / stub / pembacaan kode statis** — hanya bukti bahwa kode *seharusnya* berperilaku demikian, bukan bukti perilaku.

Aturan:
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

---

## 4. Aturan Sesi Real (Antigravity IDE)

### 4.1 Izin
- **Test real DILARANG** selama masih ada cacat logika terbuka (daftar D1–D6 di `Reviewer Chat.md`) atau belum ada izin eksplisit Reviewer/User.
- Izin diberikan hanya setelah: (a) semua cacat logika ditutup dengan test deterministik, (b) reviewer memverifikasi kode + test, (c) tidak ada perubahan belum di-commit yang memengaruhi hasil.

### 4.2 Model
- Sesi real **wajib memakai Gemini 4 Helium** (`gemini-4-hydrogen-tiered-high`), konsisten di kedua arm ON dan OFF.
- Model lain (termasuk tiered lain) tidak dihitung sebagai bukti kelulusan.

### 4.3 Prompt uji
- Prompt harus **prompt nyata user** (verbatim dari log) atau tugas segar yang valid untuk kondisi repo saat ini.
- **Dilarang** menanam nama file/symbol target, contoh jawaban, atau instruksi ekstraksi di dalam prompt.
- **Dilarang** replay bug historis yang sudah diperbaiki (premis salah) sebagai skenario uji utama — AI akan loop tanpa terminal state.
- Setiap skenario wajib punya **goal terverifikasi** (kriteria jawaban benar) yang ditetapkan sebelum run.

### 4.4 Desain A/B
- Bandingkan ON vs OFF secara **interleaved** (OFF-1, ON-1, OFF-2, ON-2, ...), sekuensial agar toggle konfigurasi tidak bentrok.
- Sesi harus **fresh** tiap run; cache Head-Shot (`headshot_tier2_cache.json`, `headshot_dedupe.json`) dibersihkan sebelum run ON (cold-start).
- Satu pasangan ON/OFF **tidak membuktikan apa-apa** (varians antar-sesi besar). Minimal pilot 8–10 pasang; keputusan statistik memakai distribusi seluruh run.
- Rubrik ground truth, budget, dan metrik **dikunci sebelum run #1** dan tidak boleh diubah setelah melihat arm ON.

### 4.5 Goal + Hard Budget
- Setiap skenario punya budget yang **identik kedua arm** dan **realistis** (dikalibrasi dari baseline OFF; OFF yang gagal karena budget tidak informatif).
- Budget tipikal (dapat disesuaikan per skenario sebelum run): `MAX_TURNS`, `MAX_TOOL_CALLS`, `MAX_WALL_SEC`.
- Melewati budget → **FAIL `over_budget_*`** dan sesi **wajib dihentikan** (snapshot transcript lalu stop via endpoint yang tersedia; tidak ada stop manual tanpa jejak).
- **PASS run** = goal tercapai + dalam budget + kualitas terjaga (tanpa edit destruktif/edit keliru).

### 4.6 Pelaporan
- **Semua run dilaporkan utuh** termasuk yang gagal; dilarang menghapus, mengulang-diam-diam, atau memfit uji agar lulus.
- Laporkan model, CID, jumlah turn/tool call, wall time, status budget, stop terverifikasi, event Head-Shot, dan call #1 hit.

### 4.7 Metrik
- **KPI utama:** pass-rate ON vs OFF; discovery round-trips sampai milestone; call-#1 hit rate.
- **Sekunder:** jumlah turn, tool call, durasi, latensi Head-Shot.
- **Guardrail:** kualitas jawaban/kerusakan file tidak boleh turun.
- Timeout dihitung **miss/kehilangan** (0 target), bukan netral.

---

## 5. Aturan Head-Shot (Perilaku yang Diharapkan)

- Prioritas: **akurasi dulu**, bukan latensi. Deadline longgar: soft 9 dtk (clamp maks 9,5 dtk), auto-extend hingga 30 dtk hanya bila koneksi sudah tersambung; hook budget 32 dtk, hook timeout 35 dtk. Timeout tidak di-retry.
- Untuk prompt tugas, Head-Shot harus memberi konteks yang berguna (kandidat entry point + alasan, premise evidence bila ada, search plan bila lemah); `skip` hanya untuk obrolan/opini/non-kode.
- Verifikasi target 3 lapis: **eksistensi** (CBM+disk) → **relevansi** (alasan jelas ke prompt/plan; skor lemah = drop) → **cakupan** (lintas subsistem jika perlu).
- `git diff` hanya sinyal untuk niat edit/continuation aktif; tidak dipakai untuk prompt meta/diskusi.
- Verifier wajib menegakkan larangan dokumen chat/koordinasi (`.md`) yang tidak diminta user — di semua mode, termasuk `tail`; `tail` hanya sah untuk niat chat-log.
- Ranking kandidat search: **relevansi dominan**; ukuran fungsi/helper hanya tie-breaker atau pertimbangan biaya.
- Framing pack harus jujur: "kandidat titik awal (non-eksklusif) + alasan"; jangan perintah "panggil persis READ_NEXT" untuk target inferred.
- Telemetri: `pack_used` menghitung `fb_read_slices` **dan** `fb_apply_edits`; `USED` harus berarti range/symbol relevan dipakai, bukan sekadar path cocok.

---

## 6. Status PASS / FAIL / HOLD

- **PASS (fix/commit)** — hanya jika: semua item terkait ditutup di kode + test deterministik lulus (dijalankan reviewer) + review kode.
- **PASS (fitur/final approve)** — hanya jika: seluruh syarat fix PASS **dan** ada bukti sesi Antigravity IDE real/otonom dengan model Gemini 4 Helium, prompt valid, goal+budget, ON vs OFF sesuai aturan bagian 4. Tanpa itu, FINAL APPROVE **dilarang**.
- **HOLD** — selama: ada cacat logika terbuka; bukti kurang (mock/replay/test stub/satu run); syarat model/prompt/budget tidak dipenuhi; ada klaim belum diverifikasi reviewer.
- **FAIL** — run/skenario yang tidak memenuhi goal/budget/kualitas, atau fix yang diklaim selesai tetapi test/verifikasi gagal.
- Reviewer menuliskan verdict + alasan berbasis bukti di `Reviewer Chat.md`; executor tidak boleh mengubah verdict reviewer.

---

## 7. Aturan Koordinasi & Integritas

- `Reviewer Chat.md` adalah media koordinasi. **Baca tail sebelum menulis**; jangan hapus entri pihak lain. Bila chat dikosongkan user, aturan permanen tetap di `Rules.md`.
- Jangan commit/push kecuali diminta user.
- Jangan hapus fitur yang masih berlaku: Prompt Polish/`prompt_improve.py`, `tactical_briefing.py`, BYOM model selector.
- Dilarang mengakali uji: menanam target di prompt, mem-fit parameter agar lulus, mengubah rubrik setelah melihat ON, menyembunyikan run gagal, atau mengklaim "selesai" tanpa menjalankan test.
- Bila sumber tidak mendukung klaim, tulis "belum terverifikasi" secara eksplisit.
