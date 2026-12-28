# AntigravityFrostByte (`frostbyte`) - Project Memory

Diperbarui: 2026-12-28 (v1.3.0). Status: aktif & teruji (`python -m pytest -q`).
Catatan ukuran: jaga file ini ringkas (`<= 8 KB` / `< 200` baris); gunakan `fb_read_slices(requests=[{"path": "MEMORY.md", "query": "<topik>"}])` untuk pembacaan terfokus.

## Prinsip & Aturan Wajib
- Penerus `rtk` sebagai hook `PreToolUse` / `PreInvocation` / `PostInvocation` + MITM proxy + MCP server + BYOM gateway.
- **Tujuan Bokir**: hemat token dan mutu diskusi dikerjakan bersamaan â€” hindari adaptive thinking mid-session karena merusak Gemini prefix cache.
- **Autonomous Audit & Fix**: saat audit/verifikasi menemukan bug nyata non-destruktif, langsung perbaiki & verifikasi kecuali user meminta analisis read-only.
- **Deploy Hook Wajib**: setelah mengubah `src/frostbyte/` atau `plugin/`, jalankan `python -m frostbyte.cli install-plugin --no-mcp`.
- **Wajib SemVer (`MAJOR.MINOR.PATCH`)**: naikkan versi di `pyproject.toml`, `src/frostbyte/__init__.py`, dan `plugin/plugin.json` setiap perubahan (patch=bugfix, minor=fitur/param baru, major=breaking).
- **Segarkan `MEMORY.md` Wajib**: update in-place tanpa menumpuk log kronologis panjang.

## Arsitektur Inti (Native, Tanpa Web Relay)
- **Executor**: model utama Antigravity pilihan user; **Helper**: `gemini-3.5-flash-lite` (router/evidence packer); **Quality Mode** ON default (`collab_blackboard.quality_mode()`).
- **Arsitektur C**: plan murni dari evidence penuh; konsensus tidak memblokir tool (`frostbyte accept` memvalidasi).
- **Supervisor** (`Start-FrostByte.bat`, `supervisor.py`, `cli.py`): Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) menjaga child process bersih saat exit.
- **MITM Prefix & Auto-Compact V2** (`mitm_pipeline.py`, `mitm_summarizer.py`, `epoch_compactor.py`, `tail_condenser.py`, `checkpoint_compactor.py`, `turn_budget.py`): menjaga KV prefix cache tetap stabil (`>=95%` hit); pin `externalize_*` + `SYS-PIN` agar tidak memicu cache drop `msg[4]_changed` / `system_changed`.
- **ContextStore & MCP** (`context_store.py`, `mcp_server.py`, `composite_tools.py`, `skeleton.py`, `symbol_reader.py`, `dev_tools.py`): `fb_read_slices` (`skeleton=true`, `query="..."`, `outline`, `symbol`, `bundle`), `fb_batch_search`, `fb_apply_edits`, `fb_diagnose`, `fb_impact`, `fb_map`, `fb_refs`, `fb_doc_drift`, `fb_execute`.
- **Prompt Improvement & UI Composer** (`src/frostbyte/prompt_improve.py`, `src/frostbyte/dashboard.py`, `src/frostbyte/static/dashboard.html`): mode `off`/`prefix`/`auto`, composer UI, dan audit evidence-backed.
- **Tutup Celah Pemborosan Token & Kebingungan AI** (`mitm_summarizer.py`, `mitm_pipeline.py`, `hook.py`): `drop_old_thoughts` LRU 16384; `hook.py` menahan advisory `waiting_main` pada mode verifier.
- **Ambang TTL Cache & Diagnostik** (`mitm_pipeline.py`, `mitm/usage.jsonl`, `mitm/debug.jsonl`): `DEFAULT_MODEL_CACHE_TTL` per model, pemantauan cache hit & cache drop per label.
- **BYOM Gateway** (`src/frostbyte/byom/`): router + circuit breaker + translator (`anthropic.py`, `openai_chat.py`, `openai_responses.py`) + ChatGPT Codex OAuth + CloudCode catalog injection + `byom/optimizer.py` + `provider_zero` persistence.

## Dilarang Dihidupkan Lagi
- **Web relay dibuang permanen** (`fc6a012`): jangan hidupkan kembali bridge web relay / API eksternal untuk mini-team internal. Folder `gemini-web2api/` hanya menunggu keputusan Bokir (bukan bagian aktif).

## Keputusan & Ambang Aktif (v1.3.0 — 2026-12-28)
- **High-Density Token Efficiency (v1.3.0, prefix-cache-safe, ceiling <= 8k uncached/turn)**:
  - `src/frostbyte/skeleton.py`: mode `skeleton=true` (AST Python + structural extractor non-Python, 60–80% lebih padat dengan nomor baris eksak) dan `query="..."` (section/bullet filter untuk docs/MEMORY/code) pada `fb_read_slices`.
  - Budget per-call & per-turn dikalibrasi efektif (<= 6k uncached/turn, ~2–4k tipikal, tanpa memotong sibling slice): `fb_read_slices` default `6144 B` (`SAFE_INLINE_OUTLINE_MAX_BYTES=6144`, multi-slice fairness `>=1024 B` remaining), `fb_batch_search` `5120 B`, `fb_impact`/`fb_doc_drift` `8000 B`, `fb_diagnose` `10000 B`, `turn_budget.py` `13000 B` (`FROSTBYTE_TURN_BUDGET_MAX_BYTES`), `Config.guard_read_turn_max_bytes` `16384 B`, Zero-Turn Prefetch `1600 B` (`pack_tools_gather_brief` `1400 B`).
  - **Tanpa adaptive thinking**: `thinkingConfig`/`thinkingLevel` tidak diubah mid-session agar prefix cache tidak invalid.
  - **5 Mechanical Hard Gates (`src/frostbyte/edit_guards.py`, `src/frostbyte/ast_member_guard.py`)**: (1) `ReadTracker` Read-Before-Edit gate (`FROSTBYTE_READ_GATE=1`), (2) AST local-import guard di `fb_apply_edits`, (3) `snap_end_line_to_function` (`+1536 B` slack maks) di `fb_read_slices`, (4) banner `NAVIGATION ONLY` pada `SKELETON`/`OUTLINE`, (5) **AST Typed-Attr & Kwarg Guard** (`check_python_members_and_kwargs`, diff-aware + multi-file staged + zero false-positive untuk `__getattr__`/`**kwargs`/open bases) + dukungan `create_if_missing: true` di `fb_apply_edits` agar file baru tetap lewat Gate #2 & Gate #5.
- **Subagent Lock Default Terkunci**: `subagent_lock.py` + `hook.py` memblokir subagent tanpa izin eksplisit dan melarang mutasi shell atas transcript/lock/`hooks.json`.
- **Cache Persistence & Compaction-on-Expiry**: `mitm_pipeline.py` menyimpan cache lintas restart; `prune_expired_tool_outputs` aktif saat expiry; `FROSTBYTE_RESTART_DEEP_PRUNE=1` (rollback `=0`).
- **BYOM P0/P1/P2 Parity + Dashboard UI (2026-12-28, v1.3.0)**: P0 selesai (`sanitize.py`, `browser_guard.py`, Claude-via-proxy + backfill + `tool_result` media + explicit `{"type":"disabled"}` saat `effort=off/none`, `\p{...}` + effort ladder + replay sanitizer, `failed_payload_endpoints`, `google.thought_signature`; adaptive thinking sengaja dilewati demi prefix cache). P1 selesai: multi-account ChatGPT/Codex pool, opt-in `Fast` (`service_tier: "priority"`), `socks5`/`socks5h` + `NO_PROXY`, per-model pricing + `FallbackAttempt` telemetry, 9 preset baru + `opencode-go` headers + `/v1/models` enrichment (hanya dialect `Kiro` opsional yang belum). P2 selesai: 4 read-only MCP tools, Catalog Fetch Tracker, CLI `byom verify|fix|env|settings|report`, IDE sync file-lock + VS Code ext + `--omit-gemini-api-key`, serta seluruh kontrol P1/P2 terhubung ke `dashboard.py` & `static/dashboard.html`.
- **FrostByte Anti-Hallucination, Read-Guard & Cache Fixes (2026-12-28)**: (1) `read_slices` (`composite_tools.py`) memakai multi-slice fair share; (2) `mcp_server.py` menerapkan guard `guard_read_turn_max_bytes` (`16 KB`) lintas panggilan `fb_read_slices` paralel dalam burst `<=4s` (trim atau arsip verbatim ke `ContextStore` tanpa meracuni `ReadTracker`; `max_bytes` eksplisit & `source_id` dikecualikan); (3) `tail_condenser.py` + `mitm_summarizer.py` (`_TailReadDedupState`) read-dedup hanya mempromosikan `fb_read_slices` ke `seen_full` bila terbukti penuh `1-N (of N)` verbatim, mendukung safe sub-range containment (`seen_ranges`), multi-file `fb_read_slices` section extraction & write-invalidation (`seen_multi_sha`), serta exact-mode repeat untuk `skeleton`/`outline`/`sigs`/`query` lengkap (tanpa pernah menyentuh `seen_full`/verbatim atau partial); (4) `mitm_pipeline.py` menetapkan TTL empiris `"neon": 1800.0` dan memperketat gate reactive compaction (`45k` / `0.40`) untuk mencegah double cache drop setelah transient `upstream_eviction`.
- **Context-Mode 3 Upgrades (2026-12-28)**: (a) `ContextStore.search` + `fb_search` mendukung RRF BM25+recency (`recency_rrf=True`, tie-break recency), `sort="timeline"`, dan `scope="project"|"session"|"events"`; (b) `ContextStore.replace_output_with_bm25_chunks` terhubung ke `PostToolUse` hook (`hook.py`, `>4 KB` non-MCP) & MITM `presend_condense` (`mitm_summarizer.py`, default `presend_condense_min_chars=4096` di `generation_shaper.py`/`mitm_pipeline.py`/`byom/optimizer.py`, pra-kirim pertama, lossless `source_id`); (c) jurnal `session_events` + FTS5 di `context.db` (`record_event`, `search_events`, `build_resume_state(max_bytes=2048)` dengan log-decay `error>decision>edit>prompt>command`) otomatis dicatat oleh MCP/hook dan disuntikkan via `SessionStart` pasca-`/compact`; (d) `fb_apply_edits` mendukung mode rentang baris `start_line`/`end_line` (langsung atau scoping `target`, tetap lewat Gate #1/#2/#5 + syntax guard), dan `CostGovernor` hard-stop di `smart_router.py` tidak lagi menyuntikkan `<SYSTEM_MESSAGE>` advisory spam.
- **Post-Compact Continuity Bundle (2026-12-28)**: `post_compact_continuity.py` + `mitm_pipeline.py` + `generation_shaper.py` menangkap working tail bersih (5 turn terakhir tanpa `thought`/image/wrapper/secret), diff kerja aktif (`git diff -U2` atau fallback `format_skeleton`), `SessionTruth` ground truth, `session_events` journal, dan `[FROSTBYTE_EPOCH_MEMORY]` yang diperluas (`post_compact_bundle_max_chars=56000`, `post_compact_tail_turns=5`, `post_compact_continuity_enabled=true`), lalu mem-pin byte-stabil ke `native_cp_pins.json` saat turn 1 pasca-`/compact` (~22–25k total token, 100% KV prefix cache hit di turn berikutnya).

## Pitfall & Catatan Operasional
- **Path berspasi**: `D:\National Seismic Instrument\AI\Super RTK` â€” selalu quote path di perintah shell.
- **Git push**: SSH/wincredman butuh interaksi; user (Bokir) yang menjalankan `git push`.
- **PowerShell 5.1**: hindari `&&`/`||` di shell command; periksa `$LASTEXITCODE`.
- **Prefix cache**: jangan ubah `system_instruction`, `tools`, `thinkingConfig`, atau mutasi message prefix yang sudah terkirim; pisahkan task panjang ke sesi baru sebelum TTL cache kadaluarsa.
- **Windows early-403 `WinError 10053`**: `BaseHTTPRequestHandler.do_POST` mengirim TCP RST jika langsung balas 403 sebelum menguras body `Content-Length` -> selalu drain body (`<= 64 KB`) sebelum kirim respons early-403.
- **urllib SOCKS5 + env `HTTP_PROXY`**: `urllib.request.build_opener` selalu memasang `ProxyHandler()` default dari env -> pasang `ProxyHandler({})` sebelum `_Socks5HTTPHandler` dan saat bypass `NO_PROXY`/loopback agar `HTTP_PROXY` MITM tidak membajak tunnel SOCKS5.

## Perintah Terverifikasi
- Test suite: `python -m pytest -q`
- Health check & hygiene: `python -m frostbyte.cli doctor`
- Prune & VACUUM `context.db`: `python -m frostbyte.cli ctx-prune`
- Sync plugin hook & rules lokal: `python -m frostbyte.cli install-plugin --no-mcp`
- Jalankan server/proxy: `Start-FrostByte.bat` atau `python -m frostbyte serve --port 8787 --mitm-port 8080`
