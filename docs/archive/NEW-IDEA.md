1. Yang Layak Diadopsi dari ai-token-saver

Cross-Turn File & Read Deduplication (_dedupe_file_blocks)

Sumber: aiproxy/stripper.py (FILE_BLOCK_RE, _dedupe_file_blocks L16-20, L128-143) memakai SHA-1 untuk mengganti blok file duplikat menjadi stub [deduped duplicate file block: <path>].
Gap di FrostByte: summarize_segment masih memproses tiap part secara stateless; file yang dibaca berulang kali atau di-paste di beberapa turn tetap diringkas sendiri-sendiri.
Cara adopsi (cache-safe): Terapkan hanya di segmen prefix yang akan dibekukan (bukan di active tail):
Lacak hash (path, start_line, end_line, content_sha256) untuk functionResponse tool baca (read_file, view_file, sqz_read_file, get_code_snippet) & blok File:/Path: di teks.
Jika ada salinan identik atau file yang sama sudah dibaca/di-write_file/edit_file ulang pada message lebih baru di segmen tersebut, ganti salinan lama dengan stub 1 baris: [deduped/superseded: <path> — latest at msg #k].

Drop thought Text Lama (Tanpa thoughtSignature) Lebih Awal

Sumber: aiproxy/stripper.py (_is_reasoning_part, L174-240) menghapus blok reasoning/thinking/thought pada turn lama.
Gap di FrostByte: _summarize_part melewatkan semua part.get("thought") secara verbatim sampai ambang Auto-Compact V2 tercapai (DEFAULT_COMPACT_MIN_MESSAGES=56 / DEFAULT_COMPACT_MIN_CHARS=160_000).
Cara adopsi: Di segmen frozen prefix, thought=True yang tidak membawa thoughtSignature aman dipangkas/didrop jauh sebelum 160k chars (opsi toggle di shaping_config.json), sementara part yang membawa thoughtSignature tetap dijaga sampai Auto-Compact epoch.

Dry-Run Mode + Safety-Skip Gate (force_dry)

Sumber: aiproxy/addon.py (_record_and_apply, L358-370) membatalkan rewrite (safety-skip-apply) jika payload >=8000 chars terpotong hingga tersisa <15%, serta menyediakan --dry-run untuk mengukur potensi penghematan tanpa mengubah body.
Gap di FrostByte: mitm_summarizer.py baru punya guard penghematan minimum (DEFAULT_MIN_REWRITE_SAVINGS_CHARS=8_000), belum punya dry_run live toggle di dashboard atau guard kehilangan konteks ekstrem pada non-compact rewrite.

Host Telemetry Sink (204) & Dollar/Spend-Velocity Telemetry

Sumber: aiproxy/addon.py (_should_block, path_is_noise), aiproxy/config.yaml (block_host_suffixes), aiproxy/pricing.py, aiproxy/stats.py.
Cara adopsi: Tambah filter path_is_noise / opsional blok telemetry IDE (Sentry/Amplitude/Segment) di frostbyte_mitm_addon.py bila traffic umum ikut lewat proxy, serta konversi metrik usage.jsonl di dashboard.py menjadi estimasi USD saved (dibedakan cached vs uncached rate Gemini) agar jelas optimasi mana yang paling berdampak ke biaya.

(Catatan opsional: aiproxy/openai_bridge.py & stripper.py juga punya jalur OpenAI/Anthropic BYOK jika kelak FrostByte ingin lintas-provider di luar Gemini/CloudCode.)

2. Yang JANGAN Diadopsi dari ai-token-saver
Sliding-window drop (max_messages: 16) & rolling truncation (recent_turn_window: 4) (config.yaml L65-75, stripper.py L290-316).
Menggeser window tiap turn membuat hash prefix berubah terus → prompt cache miss di setiap turn (di Gemini, uncached input jauh lebih mahal daripada mempertahankan prefix stabil lewat FrozenPrefixStore).
3. Ide Baru Beyond ai-token-saver (ROI Tertinggi untuk FrostByte)

Tool Declaration & Schema Minifier di Layer 2

prompt_inspector.py saat ini hanya bisa enable/disable tool secara utuh.
Ide: Tambahkan mode schema minification pada tools[].functionDeclarations[] yang tetap aktif — potong description panjang/contoh prose pada tool dan parameter JSON Schema menjadi ringkasan padat (mis. maks 120 char per deskripsi). Karena tools identik di setiap turn, tools_hash tetap konstan dan memangkas ribuan token baseline pada turn pertama & setiap cache miss.

Compact Manifest untuk <skills> & <mcp_servers> (Bukan Sekadar On/Off)

Alih-alih mematikan seluruh blok <skills> atau <mcp_servers> di prompt_inspector.py, buat opsi compress yang mempertahankan nama skill + 1 kalimat pendek / nama tool saja (membuang path Windows panjang, contoh, dan boilerplate berulang) secara deterministik.

Auto-Compact Berbasis total_chars / parts untuk Subagent (len(contents) < 3)

Di PrefixRewriter.apply, subagent atau loop tool panjang yang menumpuk puluhan functionCall/functionResponse dalam 1–2 message hanya kena _apply_parts_frozen, tidak memicu Auto-Compact V2 (DEFAULT_COMPACT_MIN_MESSAGES=56).
Ide: Izinkan Auto-Compact / intra-message part compaction aktif ketika total_chars >= threshold atau len(parts) >= N meski len(contents) < 3.

Session File-Read Cache Guard di Layer 1 (hook.py)

Saat ini process_hook_payload hanya memblokir file >150 baris (guard_read_max_lines). File <150 baris atau range kecil yang dibaca berulang kali di sesi yang sama tetap lolos.
Ide: Simpan ledger ringan per --sid (conversationId) di cache: (abs_path, start, end) -> (mtime_ns, size). Jika agent memanggil read_file/view_file lagi dengan range & (mtime_ns, size) yang sama persis (belum diedit/berubah), langsung deny dengan alasan singkat "Unchanged since earlier read in this session; reuse prior output" — hemat 100% token re-read dan memaksa agent tidak loop baca ulang.

Jika mau, langkah berikutnya bisa saya buatkan patch untuk yang paling cepat memberi dampak (misal 1. Cross-turn file/read dedup di mitm_summarizer.py, 2. Session read-dedup di hook.py, atau 3. Tool schema minifier di prompt_inspector.py).