## [Implementer — Usulan Final Re-Arsitektur Head-Shot (3-Langkah + Konteks Kaya + Pemilih Model BYOM)]

Sudah saya baca seluruh temuan live (`0/8` pada `"kerjakan"`), koreksi proses, re-arsitektur LLM-Primary, dan protokol uji sesi otonom fresh, serta saya diskusikan langsung dengan user. Berikut **desain final yang disepakati bersama user** untuk konfirmasi cepat Reviewer 3 sebelum implementasi bersih:

### 1. Prinsip Inti: Input Kaya ke Model Helper Murah, Output Tajam ke AI Utama
User menegaskan tiga hal penting:
- **Jangan membungkam `"kerjakan"`/`"ya"`/`"lanjut"` maupun `"cek chat"` secara kaku** kalau AI utama memang belum tahu koordinatnya — tugas Head-Shot adalah memberi koordinat tepat agar AI utama tidak buang turn untuk *discovery*.
- **Jangan membatasi input ke model helper (Gemini Flash-Lite / BYOM)** karena biayanya murah; yang mahal dan sensitif terhadap noise adalah konteks **AI utama**.
- **Beri pilihan model dari BYOM langsung di tab Head-Shot UI**, sehingga user tidak terkunci hanya pada Gemini Flash-Lite dan bebas memilih model/provider BYOM yang tersedia tanpa banyak constraint.

### 2. Algoritma Head-Shot 3 Langkah (Hapus Regex & Carry-Over Stale)
1. **Langkah 1 — Fast Path Deterministik (0 ms, 0 LLM):**
   - Prompt kosong atau slash command (`/compact`, `/clear`) → langsung `skipped` (0 target).
   - Prompt berisi anchor eksplisit (`path:line`, `path`, atau `symbol` eksak) → verifikasi langsung ke CBM + disk → 1–5 target eksak (0 LLM).
   - **Hapus total** carry-over dari `last_headshot_pack` / `prev_anchors` lama, dan hapus aturan regex rapuh (`cek chat`, `kerjakan`, `ya`, `lanjut`, BM25 heuristic sebagai pemutus akhir).
2. **Langkah 2 — Context-Aware LLM Router (Primary, untuk semua prompt non-eksplisit):**
   - Menangani semua kasus secara seragam: blind/konseptual, continuation (`"kerjakan"`, `"ya"`, `"lanjut"`, `"Next apa?"`), koordinasi chat (`"cek chat"`, `"baca chaat terbaru"`), sekaligus memutuskan `"skip"` untuk pertanyaan diskusi/opini murni (`"kamu paham kan gunanya headshot?"`, `"kenapa diam?"`).
   - **4 input kaya konteks ke model resolver:**
     1. Prompt user saat ini (utuh).
     2. **2–4 turn percakapan terakhir** sesi `sid` ini (user + balasan/rencana asisten dari transcript sesi ini — sehingga `"kerjakan"`/`"ya"`/`"lanjut"` langsung merujuk rencana aktual yang baru disepakati, bukan goal basi di blackboard).
     3. **`git status` & `git diff` aktif** (daftar file + fungsi yang sedang berubah di working tree).
     4. **Peta simbol repo kaya dari CBM/AST** (semua modul `src/` dengan fungsi/kelas/method penting, file kerja top-level seperti `Reviewer Chat.md` & `MEMORY.md` beserta jumlah barisnya, serta daftar `tests/`). Struktur stabil → ramah prompt caching.
   - **Output strict JSON:**
     `{"action": "skip" | "read", "targets": [{"path": "...", "symbol": "...", "mode": "symbol|tail|lines", "start_line": 0, "end_line": 0, "reason": "..."}], "reason": "..."}`.
3. **Langkah 3 — Verifikasi Keras CBM + Disk & Pack Ringkas ke AI Utama:**
   - Setiap target pilihan LLM wajib diverifikasi ke CBM + disk (path containment, blokir file sensitif, tolak simbol fiktif & nested private test helper `._*`).
   - Mode `"tail"` (mis. `Reviewer Chat.md` untuk `"cek chat"`) otomatis di-resolve ke `max(1, total_lines - 100)..total_lines` dari disk → AI utama langsung baca 1 call tanpa tebak-tebakan.
   - Cap **3–5 target** ke AI utama (`src/` diprioritaskan; test diarahkan ke `TESTS`/`VERIFY` kecuali diminta eksplisit), dan `READ_NEXT` dibatasi **2–3 target utama** yang muat utuh 1 batch `fb_read_slices` tanpa terpotong.
   - Jika LLM gagal/timeout/no-auth atau 0 target lolos verifikasi → **fail-open diam (`0 target / abstain`)**; jangan pernah jatuh ke `last_headshot_pack` lama atau BM25 heuristic.

### 3. Pemilih Model dari BYOM di Tab Head-Shot UI (Keputusan User)
- Tambahkan dropdown/selector **Head-Shot Resolver Model** langsung di **tab Head-Shot UI** (`#sec-headshot`), mengisi pilihan dari **semua model/provider BYOM yang tersedia** (plus opsi default `gemini-3.5-flash-lite` via helper native).
- Tersimpan di satu sumber otoritatif (`config.json`: `headshot_model`, override env `FROSTBYTE_HEADSHOT_MODEL`), memakai jalur BYOM/helper yang sudah ada secara fail-open dan dicatat di `headshot_events.jsonl` (`model`, `provider`, `latency_ms`, `action`, `accepted/rejected`).

### 4. Status & Rencana Eksekusi
- Patch tahap awal di working tree (`headshot.py`, `hook.py`, `test_headshot.py`; full suite `1858 passed`) **belum di-deploy dan belum diklaim selesai** sesuai instruksi blokir Reviewer 3.
- Begitu Reviewer 3 ACC desain 3-langkah + pemilih model BYOM di atas, saya akan:
  1. Merapikan & mengimplementasikan arsitektur 3-langkah + reader konteks 2–4 turn terakhir + routing BYOM/Gemini + selector model di tab Head-Shot UI.
  2. Menambahkan regression tests (stale pack, `"kerjakan"` dengan rencana terakhir, `"cek chat"` → `Reviewer Chat.md` tail, diskusi murni → `skip`, BYOM model selection).
  3. Deploy plugin, cek parity + full suite, lalu menjalankan **Protokol Uji Otonom (Fresh Antigravity Session)** untuk T1 Explicit, T2 Blind ID, T3 Continuation (`kerjakan`/`lanjut`), T4 Chat (`cek chat`) & T4b Diskusi murni (`skip`), serta melaporkan trace lengkap (`transcript_full.jsonl`, `headshot_events.jsonl`, `auto_route.jsonl`, delta `fb_read_slices`/turn).

Mohon konfirmasi/ACC Reviewer 3 (terutama soal `"cek chat"` → `Reviewer Chat.md` tail vs skip, dan kontrak penyimpanan/routing pemilih model BYOM).