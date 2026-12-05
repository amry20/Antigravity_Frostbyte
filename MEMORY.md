# AntigravityFrostByte (`frostbyte`) — Project Memory

Diperbarui: 2026-12-05. Status: aktif & teruji (`test_composite_tools` + `test_context_mode` + `test_dashboard` + `test_plugin_installer` + `test_mitm_pipeline`: `31/31` pass).

## Apa ini
Penerus plugin `rtk` (v1.0.0, rtk-ai via WinGet) sebagai **hook PreToolUse** untuk agent Antigravity/Gemini CLI. Tujuan: menahan pertumbuhan token context dengan mengondensasi output tool **sebelum** masuk context, bukan memangkas rules.

## Motivasi
- Baseline prompt harus setipis mungkin; panel Customizations Antigravity sempat 5.112/20.000 token (sudah dipangkas: 15 plugin dihapus, GEMINI.md dikurus 923 → ~503 token).
- Context itu akumulatif — tiap turn menempel. Output tool panjang (build log, test dump, file besar) adalah sumber bengkak terbesar setelah rules.
- Pengalaman user: tiap kali agent berhenti bertanya → round-trip baru mengirim ulang seluruh history → mahal. Karena itu agent dibuat autonomous (lihat GEMINI.md rule 2).

## Batas rtk lama yang mau diatasi
1. Hanya menyadap `run_command` — `view_file`/`read_url_content` lolos.
2. Deterministik murni (regex) — pola output tak dikenal (JSON nested, ANSI, tabel) lolos tanpa kondensasi.
3. Timeout 10 detik, tanpa fallback cerdas.
4. Tanpa cache — command idempoten diproses ulang tiap kali.
5. Tanpa telemetri — penghematan tidak terukur.

## Desain inti (disepakati)
```
hook PreToolUse (frostbyte) → tangkap run_command, view_file, read_url_content
  Level 1: kondenser deterministik (dedup baris, potong ANSI, collapse whitespace, head/tail)
  Level 2 (belakangan): kondenser semantik LLM flash untuk output > N KB pola tak dikenal
  Cache: hash(cmd+cwd+size) → hasil, TTL
  Ledger: token_disimpan per command/sesi → perintah stats
```

## Keputusan teknis
- Bahasa: **Python 3.11** (single-window supervisor `frostbyte serve` memakai Windows Job Object `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` untuk mematikan `mitmdump` & Web UI saat CMD ditutup).
- **MITM Prefix Summarizer (V1/V1.5 + Auto-Compact V2)**: `mitm_summarizer.py` memakai `_extract_response_text()`, `_condense_call_args()` V1.5 (`DEFAULT_CALL_ARG_TIER="content"`, `DEFAULT_CALL_ARG_BUDGET=260` & `DEFAULT_CALL_CONTENT_BUDGET=400`, plus `measure_reread_rate()` DoD), eager tail condensation bersyarat (`DEFAULT_TAIL_EAGER_MIN_CHARS=12_000` + syarat penghematan >=50% untuk `run_command`/`exec_command`/`shell_command`, melindungi `contents[-1]`), pre-send condensation yang tetap meloloskan output curated `frostbyte read|map|refs|bypass` & non-shell MCP (`sqz_*`, `codebase-memory-mcp`) sekaligus meringkas `command_status`, `read_url_content`, dan `call_mcp_tool` (`ctx_execute`/`ctx_batch`/`ctx_search`/`sqz_grep`/`sqz_list_dir`/`sqz_recall`/`search_graph`/`query_graph`/`trace_path`/`get_file_outline`/`get_architecture`/`search_web`, sementara `sqz_read_file`/`get_code_snippet` tetap verbatim & ter-dedup), `tail_read_dedup` dengan pengecekan `is not None` (aman untuk index `0`, termasuk unwrap MCP `call_mcp_tool` -> `sqz_read_file`/`get_code_snippet`), `ModelSummaryStore` (`max_entries=2048`) dengan validasi `finishReason!=MAX_TOKENS`/fragmen/budget di `_try_llm_model_condense` serta auto-evict cache fragmen rusak di `ModelSummaryStore`, guard nilai rewrite minimum (`DEFAULT_MIN_REWRITE_SAVINGS_CHARS=16_000`) & pre-compact deferral saat `auto_compact=True`, batch boundary (`DEFAULT_EXTEND_MIN=20`, `DEFAULT_EXTEND_MIN_CHARS=60_000`, `DEFAULT_EXTEND_FORCE_CHARS=120_000`), serta `FrozenPrefixStore` (`max_entries=64`, LRU `touch()`). **Auto-Compact V2** ON secara default (`DEFAULT_COMPACT_MIN_MESSAGES=40`, `DEFAULT_COMPACT_MIN_CHARS=140_000`, `DEFAULT_COMPACT_SUMMARY_BUDGET=8_000`, `compact_mode="deterministic"` / `"llm_fallback"`), dengan isolasi `session_key` idle-TTL per `Conversation ID` (`extract_session_pin_key`) yang persisten di `session_activity.json` lintas restart proxy, memicu epoch di batas `is_complete_compaction_boundary(contents)` dengan `context_config_hash` yang hanya mengunci `systemInstruction` + `tools` + `toolConfig`.
- **CLI Cache & UI**: `cache.py` mendukung regex/argumen berkutip (`_strip_safe_quoted`); `dashboard.py` (`127.0.0.1:8787`) me-render `src/frostbyte/static/dashboard.html` dengan CLI + MITM metrics, `uncached_tokens`, **Output & Thinking Tokens** (`usage.jsonl`, memisahkan Main Model vs IDE Helper termasuk `sonar`), serta toggle live **Thinking Shaping**, **Auto-Compact V2**, dan **Compact Mode** (`POST /api/shaping` → `%LOCALAPPDATA%\frostbyte\mitm\shaping_config.json`, hot-reload di `frostbyte_mitm_addon.py`).
- **Output & Thinking Token Controls & Cache Attribution**: `mitm_telemetry.py` + `frostbyte_mitm_addon.py` menangkap `usageMetadata` secara pass-through (`response.stream` SSE / JSON) + komponen hash (`sys_hash`, `tools_hash`, `gen_hash`) ke `%LOCALAPPDATA%\frostbyte\mitm\usage.jsonl` dengan pengukuran `thought_signature_*` pasca-rewrite (`result["contents"]`); `adaptive_thinking` kini **OFF by default** (`FROSTBYTE_MITM_ADAPTIVE_THINKING=0`) karena `tools/analyze_cache.py` membuktikan flip `thinkingLevel` per turn menjadi penyumbang *excess cache miss* terbesar (`1,91M` token), sementara `max_output_tokens_cap=16384` dan `thinking_budget_cap=4096` tetap aktif. `plugin/rules/AGENTS.md` menambahkan pedoman output ringkas & batching tool call.
- **Arsitektur Modular (`GLOSSARY.md`)**: `StateStore` (`state_store.py`) menyatukan `resolve_data_dir`/atomic JSON/JSONL; `ToolPolicy` (`tool_policy.py`) menyatukan unwrapping `call_mcp_tool` & klasifikasi tool; `MitmPipeline` (`mitm_pipeline.py`) memisahkan logika proxy murni dari adapter tipis `mitmproxy` di `tools/mitm/frostbyte_mitm_addon.py` (69L) dengan `_header_get()` case-insensitive & fallback JSON saat `content-type` kosong; `mitm_telemetry.py` dipecah ke `usage_collector.py`, `generation_shaper.py`, `quota_tracker.py` (+ facade); `mitm_summarizer.py` dipecah ke `tail_condenser.py`, `epoch_compactor.py`, `checkpoint_compactor.py` (+ `PrefixRewriter` facade); `output_budget.py` (`8.8 KB` UTF-8 cap + Head-Tail folding + water-filling), `batch_tools.py` (`checks`, `search`, `snapshot` di CLI), dan hook `SessionStart` (`plugin/hooks.json` -> `hook_entry.py --session-start` -> `handle_session_start()` `injectSteps`).
- **Context Mode Port (`context_store.py`, `sandbox.py`, `mcp_server.py`, `composite_tools.py`, `benchmark.py`)**: SQLite FTS5 (`porter unicode61`, BM25, `AND`->`OR`->`prefix*`->`LIKE` fallback, `@contextmanager _connect` menutup koneksi eksplisit di Windows) di `Config.context_db_path` (`context.db`); Code Mode sandbox (`execute_code`, `execute_batch`, sanitasi env secret/injection); MCP server stdio JSON-RPC 2.0 (`frostbyte mcp`: `fb_execute`, `fb_batch`, `fb_index`, `fb_search`, `fb_stats`, `fb_fetch`, `fb_read_slices`, `fb_apply_edits`, `fb_batch_search` — semua output MCP di-cap `<= 8.8 KB` UTF-8 via `cap_utf8_bytes()`); CLI `ctx-index|ctx-search|ctx-exec|ctx-batch|ctx-fetch|ctx-stats|benchmark`; `plugin/rules/AGENTS.md` memuat routing schema ringkas MCP & isolasi multimodal `>=150k` token; serta opsi MITM `externalize_large_responses` (`>=16KB` `functionResponse` -> stub + `ContextStore`, toggle di Dashboard).
- Hook plugin ditaruh di `~\.gemini\config\plugins\frostbyte\` (format hook + rules standar, client-agnostic: Gemini CLI & Antigravity).
- `rtk.exe` lama (winget rtk-ai) masih ada di mesin dan tidak dihapus — bisa jadi pembanding benchmark.

## Referensi
- Format hook plugin rtk lama: `hooks.json` PreToolUse matcher `run_command`, command = binary eksternal, timeout 10 dtk.
- Rules pendamping rtk lama: output dianggap hasil lengkap; re-run via `rtk bypass <cmd>` bila tak terpakai.
- Latar arsitektur thin-agent ada di memory sesi QwenWork (30 Nov 2026).
