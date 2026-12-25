Ya — ada beberapa temuan penting dari pola log dan kode FrostByte saat ini.

1. Diagnosis dari Log (Sesi 05:13:44 → 05:15:13)
Kabar baiknya: prefix caching sebenarnya sehat:
Sesi awal (05:10:08–05:11:01): ~97% cached (82.5k–83.9k dari 84.8k–86.3k).
Sesi baru (05:13:44–05:15:13, 13 call berbayar dalam ~89 detik): total 530,467 prompt tok, 451,771 cached (85.2%), 78,696 uncached.
Masalah sebenarnya bukan cache miss, melainkan input baru yang terlalu gemuk sebelum masuk histori:
shaped -8,344 stripped itu konstan (stripping statis system/tools), tidak menahan pertumbuhan dinamis per turn.
Konteks naik dari 10,721 → 74,671 (+63,950 token dalam 12 turn, rata-rata ~5,329 tok/turn).
2 lonjakan saja menyumbang ~36% dari seluruh pertumbuhan: 05:14:50 (+11,656 tok) dan 05:15:07 (+11,476 tok).
Di tengah itu ada pola menarik: cached turun persis -2,049 token di dua titik (05:15:03: 61,538 → 59,489, dan 05:15:13: 73,964 → 71,915), plus ada 1 call 0/0/0 (05:14:58). Itu layak dicek di debug.jsonl karena kelihatannya ada tail/chunk ~2k token yang tidak ter-cache atau ikut tergeser.
2. Kenapa Kode Saat Ini Meloloskan +3k s.d. +11.6k/Turn?

Pada arsitektur prefix caching, satu-satunya waktu "gratis" untuk memangkas token adalah sebelum pesan pertama kali dikirim (pre-send). Di kode sekarang, ada 4 celah yang membiarkan payload besar lolos lalu "terkunci permanen":

externalize_preserve_latest=True mengunci output raksasa selamanya di prefix hangat
Di context_store.py dan mitm_pipeline.py, output tool >= externalize_min_bytes (20,480 B di config / 32,768 B default kode di generation_shaper.py) pada contents[-1] sengaja dibiarkan raw, lalu di-pin ke externalize_raw_indices agar tidak merusak cache di turn berikutnya.
Efeknya: output +11.5k tok yang cuma perlu dibaca sekali akhirnya ikut terbawa sampai TTL habis / restart / hard cap 160k.

Pre-send condense terlalu ketat dan tidak mencakup tool baca

PRESEND_CONDENSE_TOOLS (tool_policy.py) tidak mencakup read_file / fb_read_slices / get_code_snippet.
_apply_tail_presend_and_dedup (mitm_summarizer.py) me-skip is_curated_cmd, punya batas presend_condense_min_chars=8000, dan menolak seluruh hasil kompresi jika penghematannya < 50% (raw_len - out_len < max(min_chars // 2, raw_len // 2)). Output 10 KB yang bisa dipangkas jadi 5.5 KB akhirnya tetap dikirim mentah.

Cap MCP default pas dengan ukuran lonjakan di log
fb_read_slices (16 KB ≈ 4k tok) dan fb_batch_search (12–16 KB ≈ 3–4k tok) persis seukuran lonjakan +3.3k..+5.7k/turn di log. Jika 2–3 tool dipanggil paralel dalam satu turn, langsung tembus +11.5k.

PrefixRewriter praktis tidak pernah aktif selama sesi hangat (by design)
Di mitm_summarizer.py dan mitm_summarizer.py, rewrite_bust_ratio=2.5 mewajibkan saved >= 2.5 * (base_prefix_chars + out + tail_chars). Begitu prefix + system ada isinya, syarat itu hampir mustahil terpenuhi — memang benar supaya tidak menghancurkan cache, tapi artinya kontrol pertumbuhan wajib terjadi sebelum masuk histori atau saat cache sudah dingin (helium TTL 105s).

3. Strategi Khusus yang Paling Efektif (Aman untuk Cache)

Urut dari ROI tertinggi dan risiko cache-bust paling rendah:

Ubah externalize_preserve_latest menjadi Selective Preserve (bukan all-tools)

Jangan mem-pin semua tool contents[-1] ke raw.
Simpan raw hanya untuk output presisi/edit (mis. diff, test error/traceback pendek, atau read_file ber-range eksplisit <16 KB).
Untuk output besar >=12–16 KB dari discovery/search/map/log/JSON/command non-error, langsung arsipkan ke ContextStore sebelum turn pertama dikirim (head+tail + recovery hint fb_search(source_id=...)). 0 cache bust, langsung memotong lonjakan +11.5k → ~0.7–1.2k tok.

Tambahkan Per-Turn Cumulative Budget (bukan hanya per-call cap)

Saat model memanggil 3–4 tool paralel, tiap call bisa lolos di bawah 16 KB, tapi total 1 turn jadi 45 KB (+11.5k tok).
Terapkan batas kumulatif per turn di MCP/pre-send (mis. total <= 16–20 KB / ~4–5k tok). Jika terlewati, simpan payload terbesar di turn itu ke ContextStore atau turunkan ke ringkasan + ID sebelum keluar ke API.

Longgarkan syarat minimal penghematan khusus pesan baru (belum ter-cache)

Di _apply_tail_presend_and_dedup (mitm_summarizer.py:952), karena pesan ujung belum pernah ada di cache, biaya rewrite = 0. Turunkan ambang dari >= 50% menjadi mis. >= 25–30% dan >= 1,500 chars (serta evaluasi ulang is_curated_cmd untuk output raksasa yang tidak ter-condense).

Maksimalkan Cold-Cache Opportunistic Pruning khusus helium (TTL = 105s)

Saat cache sudah dipastikan dingin (idle >= 105s di helium), Compaction-on-Expiry sudah berjalan — tapi ambang saat ini (min_chars=6144 di mitm_pipeline.py/context_store.py) membiarkan banyak tool response ukuran sedang (2.5–5.5 KB, persis pola 05:14:02..05:14:35) lolos semua.
Saat mode cold-cache: turunkan min_chars secara adaptif (mis. 1,500–2,000 chars untuk tool response lama di belakang keep_tail_msgs=4..6), karena toh cache sedang miss. Itu mencegah sesi kembali mulai dari 60k–86k saat Anda jeda >2 menit.

Kompresi Round-Trip di Sisi Workflow (Kurangi Jumlah Turn)

Log menunjukkan 12 turn dalam 89 detik untuk serangkaian call 3–5k tok. Menggabungkan investigasi lewat fb_execute / fb_batch (1 turn menghasilkan ringkasan 500–1,000 tok) jauh lebih hemat daripada 4–5 turn terpisah yang masing-masing menumpuk tool args + output + akumulasi prefix.