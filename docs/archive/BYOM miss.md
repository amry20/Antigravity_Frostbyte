Used MCP tool: codebase-memory-mcp/list_projects
Used MCP tool: frostbyte/fb_map
Used MCP tool: frostbyte/fb_read_slices
Ran clone agy-byom and list files
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_map
Ran list agy-byom non-test internal files
Ran read agy-byom architecture and ADRs
Used MCP tool: codebase-memory-mcp/index_status
Used MCP tool: frostbyte/fb_read_slices
Ran read rest of agy-byom ARCHITECTURE.md
Ran read agy-byom ADRs 0001-0003
Ran read recent agy-byom CHANGELOG.md
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_batch_search
Ran read agy-byom CHANGELOG v1.5.5 to v1.5.13
Ran outline all agy-byom Go packages and symbols
Used MCP tool: frostbyte/fb_read_slices
Ran outline remaining agy-byom Go packages
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_batch_search
Used MCP tool: frostbyte/fb_read_slices
Ran locate key agy-byom protocol & proxy features
Used MCP tool: frostbyte/fb_read_slices
Ran read agy-byom Anthropic thinking & adaptive logic
Ran read agy-byom sanitize.go and responses.go helpers
Ran read agy-byom browserguard, presets, and opencode_go
Ran read agy-byom openai.go Google sigs and proxy.go fallback loop
Ran read agy-byom backfill, adaptive thinking, and Codex replay sanitize
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_batch_search
Ran read agy-byom presets.go and trim.go
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices
Ran clean up temporary agy-byom clone
Used MCP tool: frostbyte/fb_read_slices
Used MCP tool: frostbyte/fb_read_slices

Berikut hasil audit perbandingan langsung antara implementasi BYOM di workspace **FrostByte** (`src/frostbyte/byom/`, `dashboard.py`, `cli.py`, `mcp_server.py`) terhadap source terbaru **`minhdevtry/agy-byom` (`v1.5.13`)**.

Secara umum, FrostByte sudah mengadopsi banyak fondasi inti `agy-byom` (parity pass `2026-12-27`), tetapi ada beberapa **celah protokol kritis (rawan HTTP 400 / loop)**, **celah keamanan lokal**, serta **fitur esensial operasional & ChatGPT OAuth** yang masih terlewat.

---

### 1. P0 — Esensial & Kritis (Dampak Langsung ke HTTP 400, Loop Tool, & Keamanan)

1. **Anthropic Thinking Boundary & Adaptive Thinking belum lengkap (ADR-0002)**
   - **Claude via proxy pihak ketiga masih bocor unsigned thinking**: [anthropic.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/anthropic.py#L173) hanya mengecek `is_official_anthropic_url(provider.base_url)`, tidak mengecek `"claude" in model.id.lower()` (di `agy-byom` `translate_req.go:129`: `opts.OfficialAnthropic || contains(model.ID, "claude")`). Model Claude lewat proxy/aggregator Anthropic-compatible akan gagal validasi signature (HTTP 400).
   - **Tidak ada `backfillAnthropicThinkingBlocks` untuk non-Claude**: Untuk endpoint non-Claude Anthropic-compatible (DeepSeek, MiniMax, Kimi) dalam mode thinking, saat turn `assistant` berisi `tool_use` tanpa blok `thinking` di depan (mis. setelah handoff orchestrator → executor), `agy-byom` (`translate_req.go:350-404`) menyisipkan placeholder `{"type":"thinking","thinking":"..."}`. FrostByte belum memilikinya → rawan HTTP 400 pada multi-turn tool loop.
   - **Tidak ada Anthropic Adaptive Thinking (`thinking.type = "adaptive"` + `output_config.effort`)**: [anthropic.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/anthropic.py#L343-L353) hanya mengirim `{"type": "enabled", "budget_tokens": ...}`. Belum mendukung mode `adaptive` (standar Claude 4.6+), belum mengirim `{"type": "disabled"}` secara eksplisit saat effort `off`/`none`, dan belum auto-disable thinking untuk utility call kecil (`max_tokens <= 256`).
   - **Media di dalam `functionResponse` (`tool_result`) hilang**: [anthropic.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/anthropic.py#L222-L226) dan [L287-L292](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/anthropic.py#L287-L292) memipihkan `tool_result.content` ke string via `extract_function_response_text(fr)`. Di `agy-byom` (`translate_req.go:408`, `anthropicToolResultContent`), nested `parts` gambar (mis. screenshot dari browser subagent) dipertahankan sebagai content block `[text, image]`.

2. **Sanitasi Degraded Tool Calls & Leaked Tool Markup belum ada**
   - Di `agy-byom` (`internal/protocol/sanitize.go:153-263`), `neutralizeDegradedToolCalls` dan `stripLeakedToolMarkup` mengonversi history `tool_use` berargumen kosong yang sebelumnya memicu error validasi menjadi teks biasa serta menghapus markup tool bocor (XML/FIM) dari teks assistant. Tanpa ini, model non-Gemini cenderung meniru pola rusak dari history dan terjebak loop `invalid arguments`. FrostByte saat ini baru punya pairing orphan (`_sanitize_anthropic_tool_pairs` / `_sanitize_openai_messages`).

3. **Celah Kompatibilitas OpenAI Responses / Codex (`openai_responses.py`)**
   - **Tidak ada pembersihan Unicode property regex (`\p{...}` / `\P{...}`) pada JSON Schema tools**: Backend Codex menolak `pattern` schema dengan `\p{...}`/`\P{...}` dengan HTTP 400 (`agy-byom` `responses.go:585-607`). Baik [translators/__init__.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/__init__.py#L30-L82) maupun [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L275-L290) belum menghapusnya.
   - **Validasi ladder effort per backend belum ketat**: [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L292-L300) hanya memetakan `none`/`max`, belum punya `filterSupportedEfforts` / `codexSupportedEfforts` / `officialOpenAIResponsesEfforts` untuk mencegah effort tak didukung dikirim ke upstream.
   - **Sanitizer defensif replay items (`sanitizeCodexReplayItems`)**: Belum ada filter eksplisit untuk membuang `item_reference` atau server-generated item IDs (`rs_`, `fc_`, `resp_`, `msg_`) pada payload replay `store: false`.

4. **Celah Keamanan Lokal: Browser CSRF & DNS-Rebinding Guard (`browserguard.go`)**
   - **Gateway BYOM tanpa proteksi browser sama sekali**: [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L606-L645) tidak memeriksa header `Origin`, `Sec-Fetch-Site`, maupun validasi loopback pada `Host`. Halaman web berbahaya di browser lokal bisa memicu request ke gateway lokal dan menghabiskan kuota/API key.
   - **Proteksi `/api/byom/*` di dashboard masih terlalu tipis**: [dashboard.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/dashboard.py#L1981-L1985) hanya memblokir `Sec-Fetch-Site == "cross-site"` pada `POST`. Ini belum memvalidasi `Origin` (termasuk `Origin: null` / scheme asing), belum memvalidasi loopback `Host` (rentan DNS rebinding karena `Sec-Fetch-Site` jadi `same-origin`), dan belum melindungi endpoint `GET` sensitif (`/api/byom/state`, `/api/byom/chatgpt/quota`).

5. **Payload Error Fallback Cap (ADR-0003) belum men-skip endpoint yang sama**
   - [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L951-L957) sudah membatasi `payload_fallbacks >= 1` (maks 2 percobaan), tetapi **tidak melacak `failedPayloadEndpoints` (dialect + host)** seperti `agy-byom` (`proxy.go:338-344`). Jika target fallback berikutnya berada di dialect & host yang sama, percobaan ke-2 terbuang percuma ke endpoint yang sama alih-alih melompat ke endpoint berbeda.

6. **Google OpenAI-Compatible `extra_content.google.thought_signature`**
   - [openai_chat.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_chat.py) belum meneruskan/menangani `extra_content.google.thought_signature` (`googleToolCallExtra` di `agy-byom` `openai.go:481-502`), yang dibutuhkan bila pengguna menghubungkan Google AI Studio (`generativelanguage.googleapis.com/v1beta/openai`) atau proxy OpenAI-compat untuk Gemini 2.5+/3+.

---

### 2. P1 — Fitur Penting / High-Value yang Belum Ada

1. **Multi-Account ChatGPT / Codex Pool (`internal/auth/pool.go`)**
   - [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py) masih **single-account**. `agy-byom` sudah memiliki multi-account pool: login banyak akun, mode `priority`/`round-robin`, sticky session lock, cooldown per akun + auto-failover saat 429/quota habis tanpa memicu circuit breaker provider (`isAccountPoolCooldown`), serta kontrol enable/disable/reorder/reset-cooldown per akun.
2. **Opt-in `Fast` Switch (`service_tier: "priority"`) & Pelacakan Service Tier**
   - Belum ada di [config.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/config.py), [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py), maupun telemetri (`gateway.py`). Di `agy-byom` v1.5.12+, toggle `Fast` per model ChatGPT OAuth `gpt-*` mengirim `service_tier: "priority"` dan mencatat tier yang benar-benar dikembalikan upstream untuk verifikasi.
3. **Outbound Proxy: dukungan `socks5`/`socks5h` & `NO_PROXY`**
   - [config.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/config.py#L282-L303) & [transport.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/transport.py#L38-L41) hanya menerima `http://`/`https://` (tanpa `socks5`/`socks5h`) dan belum menghormati `NO_PROXY` saat `proxy_url` terisi.
4. **Pricing per Model & Telemetri Fallback Chain Terstruktur**
   - [config.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/config.py) belum menyimpan harga per model (`input_per_m`, `output_per_m`, `cache_read_per_m`, `cache_create_per_m`) sehingga belum ada perhitungan *Configured Estimated Cost* vs *Reference API Equivalent*.
   - Telemetri BYOM belum menyimpan ringkasan 1-record berisi rantai `FallbackAttempt` (`skipped_breaker`, `skipped_context`, `root_class`, `subagent_mode`, `account_id`, `service_tier`) seperti `internal/telemetry/store.go`.
5. **Preset Provider & Metadata Discovery Parity**
   - Preset yang ada di `agy-byom` (`internal/config/presets.go`) tetapi belum ada di [config.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/config.py#L22-L204): `openai-responses` (API resmi OpenAI Responses, terpisah dari ChatGPT Codex OAuth), `gemini` (Google AI Studio OpenAI-compat), `aimlapi`, `undersky`, `nvidia`, `codestral`, `cerebras`, `workers-ai`, `kiro`, serta header sesi khusus `opencode-go` (`opencode_go.go`).
   - `fetch_provider_models` ([gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L141-L227)) belum mem-parse enrichment metadata seperti `supported_parameters` (untuk `tools`), `max_output_tokens`, maupun pricing keys dari `/v1/models`.
6. **Provider Dialect Kiro (`protocol/kiro.go`, `auth/kiro.go`)**
   - Belum ada dukungan backend Kiro (AWS/Claude via `kiro-cli` OAuth & EventStream framing) jika memang ditargetkan.

---

### 3. P2 — Operasional, Diagnostik, IDE Sync & MCP

1. **Read-Only BYOM MCP Tools (ADR-0001)**: [mcp_server.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mcp_server.py) belum mengekspos tool read-only (`byom_status`, `byom_stats`, `byom_routes`, `byom_models`) agar agent bisa memeriksa status/rute/model BYOM tanpa risiko spend.
2. **Diagnostik Picker & CLI Parity (`cli.py`)**: [cli.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/cli.py#L620-L670) belum memiliki:
   - `byom verify` + **Catalog Fetch Tracker** (`GET /api/v1/catalog/fetches` di `catalogfetch.go`) untuk membuktikan apakah `language_server` / `agy` benar-benar menarik catalog BYOM saat troubleshooting model hilang dari picker.
   - `byom fix` (auto-repair aman: bersihkan `fallback_order` yatim, sync ulang, rapikan permission vault).
   - `byom env` (`--shell sh|powershell|fish|json`) untuk menyuntik env ke sesi `agy` CLI polos tanpa `GEMINI_API_KEY` yang berpotensi mengganggu native Orchestrator.
   - `byom settings` + flag reasoning pada `add-provider` (`--reasoning`, `--efforts`, `--default-effort`, `--hidden`).
   - `byom report` (ekspor laporan diagnostik Markdown teredaksi).
3. **IDE Sync Parity (`ide_sync.py`)**:
   - Belum mendukung opt-in **VS Code Antigravity Extension routing** (`google.google-antigravity` / Hub settings) dan belum ada cross-process file lock saat memodifikasi `settings.json`.
   - **Catatan verifikasi khusus**: [ide_sync.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/ide_sync.py#L467-L470) menyuntikkan `GEMINI_API_KEY` ke `languageServerEnv` IDE; di `agy-byom` (#62), kehadiran `GEMINI_API_KEY` di lingkungan `agy` dapat mengganggu alur native Orchestrator (sehingga `agy-byom env` sengaja memakai `GOOGLE_API_KEY` saja untuk CLI).

---

### 4. Yang Sudah Terverifikasi Ada / Digantikan di FrostByte (Tidak Perlu Duplikasi)

- **Sudah ada & sejajar**: `sanitize_cloudcode_doc`, `CASCADE_USE_EXPERIMENT_CHECKPOINTER` + `modelExperiments`, SVG icon offline, `groupedModels` + `unlock_orchestrator` ([catalog.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/catalog.py)); scoped `ReplayCache` tanpa synthetic signature di wire ([replay_cache.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/replay_cache.py)); `ToolResponseContext` & perbaikan JSON-object string / `ArtifactMetadata` ([tool_args.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/tool_args.py)); deteksi subagent + fix header `"You are Antigravity"`, compaction decoupling, background guard, multimodal reroute, hidden models, `fallback_on_statuses`, error classification + breaker-neutral moderation/cancel + context-overflow `min_context_window` ([router.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/router.py), [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py)); `uses_developer_prefix` untuk GPT >= 6.2 & `session-id`/`prompt_cache_key` Codex ([openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py)); JSONC patch & probe `agy` 1.5.30+ object-vs-array `customModels` ([ide_sync.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/ide_sync.py)).
- **Digantikan secara arsitektural oleh FrostByte**: `TrimGeminiContext` sudah digantikan lebih jauh oleh [optimizer.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/optimizer.py) (prefix rewriting, ContextStore externalization, compaction-on-expiry); Desktop env hook, dual HTTP/HTTPS TLS, Win32 Root CA export, dan background supervisor `agy-byom` sebagian besar sudah digantikan oleh MITM proxy + Windows Job Object supervisor di FrostByte.

---

### Rekomendasi Urutan Perbaikan
Jika ingin segera menutup gap paling berdampak dengan diff terkecil:
1. **Batch P0 (Prioritas utama)**: perbaiki boundary `claude` + `backfillAnthropicThinkingBlocks` + `adaptive` thinking + `tool_result` media di `anthropic.py`; tambahkan `neutralizeDegradedToolCalls` / `stripLeakedToolMarkup`; tambahkan `stripUnicodePropertyPatterns` + effort ladder guard di `openai_responses.py`; pasang `browser_request_allowed` (validasi `Host` loopback + `Origin` + `Sec-Fetch-Site`) di `gateway.py` & `dashboard.py`; tambahkan `failed_payload_endpoints` di `gateway.py`; tambahkan `extra_content.google.thought_signature` di `openai_chat.py`.
2. **Batch P1**: `service_tier: "priority"` (`Fast` toggle), multi-account pool di `chatgpt_auth.py`, preset `openai-responses` + `gemini`, serta pricing + structured fallback chain telemetry.
3. **Batch P2**: `byom verify` + catalog fetch tracker + read-only BYOM MCP tools.

Jika Anda ingin saya langsung mengimplementasikan **Batch P0** (atau subset tertentu dari daftar di atas), beri tahu saja.